"""独立P入力とnative peerの起動handshake。通常wire3はready完成を呼出元へ分離する。"""
from copy import deepcopy
import json
from pathlib import Path
import threading
import struct
import time

from . import mod_control_operations as operations
from . import mod_control_wire as wire
from .build_inputs import canonical, regular_bytes
from .registry import require
from .runtime_bundle import _read_managed_profile, validate_bundle_managed_launch, validate_managed_launch, verify_bundle


def _admission(connection, row):
    gate = connection.execute("SELECT * FROM run_admission WHERE run=?", (row["run_id"],)).fetchone()
    run = connection.execute("SELECT record FROM runs WHERE id=?", (row["run_id"],)).fetchone()
    require(gate is not None and run is not None, "PROOF_REQUIRED", "run受付正本がありません")
    record = json.loads(run[0])
    require(all(gate[k] == row[v] for k, v in (("instance", "id"), ("lease", "lease"),
            ("epoch", "epoch"), ("generation", "generation")))
            and gate["nonce"] == record["nonce"] and type(gate["revision"]) is int
            and gate["start_operation"] == record["startOperationId"],
            "STALE_RUN", "受付正本のlease・世代・nonceが一致しません")
    return dict(gate)


def _require_open(connection, row, *, revision=None):
    gate = _admission(connection, row)
    require(row["state"] == "RUNNING" and not row["pending"] and gate["gate"] == "OPEN",
            "CONTROL_BLOCKED", "このrunの新規受付は閉じています")
    require(revision is None or type(revision) is int and gate["revision"] == revision,
            "STALE_OPERATION", "受付revisionが変更されました")
    return gate["revision"]


def _change(connection, row, revision, state):
    gate = _admission(connection, row)
    require(type(revision) is int and revision == gate["revision"],
            "STALE_OPERATION", "受付revisionが変更されました")
    changed = connection.execute("UPDATE run_admission SET gate=?,revision=revision+1 WHERE run=? AND revision=?",
                                 (state, row["run_id"], revision))
    require(changed.rowcount == 1, "STALE_OPERATION", "受付正本が変更されました")
    return revision + 1


def _touch(connection, row):
    gate = _admission(connection, row)
    return _change(connection, row, gate["revision"], gate["gate"])


def _reply(request, context, phase):
    version = wire._json(request[4:]).get("version")
    require(type(version) is int and version in (2, 3), "INVALID_INPUT", "明示wire版が必要です")
    message = wire._decode_profile_frame(request, version)
    payload = {"requestBodySha256": wire.sha256(request[4:])}
    if phase == "GRANT":
        require(message["type"] == "request" and message["phase"] == "HELLO", "INVALID_INPUT", "HELLOが必要です")
        payload["management"] = deepcopy(context["management"])
    else:
        require(message["type"] == "request" and message["phase"] == "BOUND", "INVALID_INPUT", "BOUNDが必要です")
        state = wire._status(wire._inner(message["payload"], "statusJson", "statusJsonSha256"), "Running")
        payload["statusJsonSha256"] = message["payload"]["statusJsonSha256"]
        payload.update({key: state[key] for key in ("worldUuid", "runUuid", "stateRevision")})
    payload["profileEvidenceSha256"] = message["payload"]["profileEvidenceSha256"]
    response = dict(message, type="response", phase=phase, payload=payload)
    body = json.dumps(response, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    return struct.pack(">I", len(body)) + body


class _Startup:
    """inventoryの各instanceに同期1枠。呼出元は共有4workerへ待機処理を載せない。

    transportと受信原文を寿命中保持する。未知終端のsessionを新runへ再利用しない。
    通常wire3の承認供給と専用受信進行はManagedRuntimeが所有する。
    """
    def __init__(self, runtime, transport, *, version=2):
        self.version = version
        self.decode = wire.decode_frame_v3 if version == 3 else wire.decode_frame_v2
        self.binding = wire.correlate_binding_v3 if version == 3 else wire.correlate_binding_v2
        self.grant = wire.correlate_grant_v3 if version == 3 else wire.correlate_grant_v2
        self.response = wire.correlate_response_v3 if version == 3 else wire.correlate_response_v2
        self.runtime = runtime
        self.registry = runtime.registry
        self.transport = transport
        self.instances = {item["instanceId"] for item in self.registry.inventory["instances"]}
        self.sessions = {}
        self.lock = threading.Lock()

    def _row(self, connection, token, context, revision, published=None):
        row = dict(self.registry._instance(connection, token["instanceId"]))
        self.registry._token(row, token)
        descriptor, raw = wire._profile_context(context, self.version)
        record = connection.execute("SELECT record FROM runs WHERE id=?", (row["run_id"],)).fetchone()
        require(record is not None, "PROOF_REQUIRED", "Pのrun正本がありません")
        run = json.loads(record[0])
        require(row["state"] == ("STARTING" if published is None else "RUNNING")
                and row["pending"] == (1 if published is None else 0)
                and (published is None or row["runtime_proof"] == published[0])
                and descriptor["runtimeRunId"] == row["run_id"] and descriptor["startNonce"] == run["nonce"]
                and descriptor["artifactId"] == row["artifact"]
                and descriptor["runtimeManifestHash"] == run["manifestHash"]
                and descriptor["instanceId"] == row["id"] and descriptor["managementRoot"] == str(self.registry.root)
                and descriptor["leaseId"] == row["lease"] and descriptor["epoch"] == row["epoch"]
                and descriptor["generationId"] == row["generation"],
                "STALE_RUN", "P正本とstartup contextが一致しません")
        require(not row["writers"] and not row["children"]
                and not connection.execute("SELECT 1 FROM writer_sessions WHERE instance=? AND status!='CLOSED'", (row["id"],)).fetchone()
                and not connection.execute("SELECT 1 FROM reservations WHERE instance=? AND reference LIKE 'writer-call:%'", (row["id"],)).fetchone(),
                "WRITER_PENDING", "GRANT前のwriter drainが未完了です")
        gate = _admission(connection, row)
        operation = connection.execute("SELECT * FROM runtime_operations WHERE id=?", (gate["start_operation"],)).fetchone()
        require(operation is not None and operation["command"] == "start" and operation["status"] == ("PENDING" if published is None else "COMPLETED")
                and (published is None or operation["response"] == published[0])
                and operation["instance"] == row["id"] and operation["fingerprint"] == run["startRequestHash"],
                "STALE_OPERATION", "元起動予約の所有・状態・指紋が一致しません")
        reservation = connection.execute("SELECT 1 FROM reservations WHERE operation=? AND reference=? AND instance=? AND lease=? AND epoch=?",
                    (operation["id"], "artifact:" + row["artifact"], row["id"], row["lease"], row["epoch"])).fetchone()
        require(bool(reservation) == (published is None),
                "STALE_OPERATION", "元artifact予約のbindingが一致しません")
        gate["start_fingerprint"] = operation["fingerprint"]
        require(type(revision) is int and gate["revision"] == revision + (published is not None)
                and gate["gate"] == ("CLOSED" if published is None else "OPEN")
                and (published is None or canonical({k:v for k,v in gate.items() if k != "start_fingerprint"}) == published[1]),
                "CONTROL_BLOCKED", "元の閉門revisionが必要です")
        return row, descriptor, raw, gate

    def _session(self, token, profile_raw, launch_context, observed, context):
        token, launch_context, observed, context = deepcopy((token, launch_context, observed, context))
        require(token["instanceId"] in self.instances, "NOT_FOUND", "inventory外のinstanceです")
        with self.lock:
            require(token["instanceId"] not in self.sessions, "CONTROL_BUSY", "同instanceのstartup資源を保持中です")
            session = {"token": token, "context": context, "profile_raw": profile_raw, "launch_context": launch_context,
                       "observed": observed, "request": None, "hello": None, "origin": None,
                       "checkpoint": None, "active": True, "endpoint": None, "connection": None}
            self.sessions[token["instanceId"]] = session
        return session

    def _prepare(self, session, revision, deadline, endpoint, *, bound=None):
        token, context = session["token"], session["context"]
        profile_raw, launch_context, observed = (session[key] for key in ("profile_raw", "launch_context", "observed"))
        if bound is not None:
            bound()
        require(type(profile_raw) is bytes and wire.sha256(profile_raw) == context["expectedEvidence"]["profileSha256"],
                "PROFILE_MISMATCH", "明示profile原bytesがP期待値と一致しません")
        validate_managed_launch(_read_managed_profile(profile_raw), launch_context, observed)
        bundle = Path(launch_context["bundle"])
        manifest = verify_bundle(bundle)
        candidate = "launch/managed-postgresql-candidate.json" if manifest["schemaVersion"] == 3 else "launch/managed-server-candidate.json"
        require(any(item["path"] == candidate and item["sha256"] == wire.sha256(profile_raw)
                    and item["size"] == len(profile_raw) for item in manifest["files"]),
                "PROFILE_MISMATCH", "bundleのcandidate原bytesと明示profileが一致しません")
        manifest_hash = wire.sha256(regular_bytes(bundle / "runtime.json"))
        validate_bundle_managed_launch(bundle, launch_context, observed)
        if bound is not None:
            bound()
        with self.runtime._transaction(token["instanceId"]) as connection:
            row, descriptor, raw, gate = self._row(connection, token, context, revision)
            if bound is None:
                require(gate["descriptor_hash"] is None, "CONTROL_BUSY", "一度結束したstartupを再実行しません")
            else:
                bound(connection)
                require(revision == 1 and gate["descriptor_hash"] == wire.sha256(raw),
                        "CONTROL_BLOCKED", "元CLOSED/1と同じdescriptor原文が必要です")
            generation = self.registry.root / "instances" / row["id"] / "generations" / row["generation"]
            require(bundle == generation / "runtime" and launch_context["run"] == str(generation)
                    and manifest["artifactId"] == row["artifact"] and manifest_hash == descriptor["runtimeManifestHash"],
                    "PROFILE_MISMATCH", "固定generationの検証済みbundleが必要です")
            require(launch_context["instanceId"] == row["id"] and launch_context["generationId"] == row["generation"]
                    and launch_context["startNonce"] == descriptor["startNonce"]
                    and launch_context["controlDescriptor"] == wire.descriptor_path(descriptor)
                    and launch_context["controlDescriptorSha256"] == wire.sha256(raw),
                    "PROFILE_MISMATCH", "独立launch入力とdescriptorが一致しません")
            transport_context = {"managementRoot": str(self.registry.root), "instanceId": row["id"],
                "leaseId": row["lease"], "epoch": row["epoch"], "generationId": row["generation"],
                "runtimeRunId": row["run_id"], "controller": deepcopy(context["management"]["controller"]),
                "descriptorSha256": launch_context["controlDescriptorSha256"]}
            session["origin"] = (gate["start_operation"], gate["start_fingerprint"])
            session["checkpoint"] = ({key: row[key] for key in
                ("id", "lease", "epoch", "generation", "artifact", "run_id")}, gate["revision"], wire.sha256(raw), gate["nonce"])
            if bound is None:
                revision = _change(connection, row, revision, "CLOSED")
                connection.execute("UPDATE run_admission SET descriptor_hash=? WHERE run=?", (wire.sha256(raw), row["run_id"]))
            else:
                bound(connection)
        session["endpoint"] = endpoint if endpoint is not None else self.transport.create(transport_context, raw)
        if bound is not None:
            bound()
        return revision

    def start(self, token, *, profile_raw, launch_context, observed, context, revision, deadline,
              endpoint=None, defer_ready=False):
        """Pが独立保持するexact入力で2往復する。承認やMの実起動を代行しない。

        ACK原文をcommit後に送信し、同run/revisionでOPENとRUNNINGを同時確定する。
        送信/保存不明時は門を開けず、完成済み原応答をUNKNOWNへ格下げしない。
        """
        session = self._session(token, profile_raw, launch_context, observed, context)
        token, context = session["token"], session["context"]
        try:
            revision = self._prepare(session, revision, deadline, endpoint)
            channel = session["endpoint"].accept(context["owner"], deadline)
            session["connection"] = channel
            hello = channel.receive_frame(deadline)
            session["request"] = session["hello"] = hello
            grant_frame = _reply(hello, context, "GRANT")
            self.grant(hello, grant_frame, context)
            pg = self.runtime.postgresql.get(token["instanceId"])
            if pg is not None:
                pg.grant(token, context, deadline, verify=lambda connection: self._row(connection, token, context, revision)[3])
            self._save(token, context, revision, hello, grant_frame, deadline)
            require(time.monotonic() < deadline, "START_TIMEOUT", "GRANT送信前に起動期限を超過しました")
            require(channel.send_frame(grant_frame, deadline) == len(grant_frame),
                    "CONTROL_UNKNOWN", "GRANT全bytesの送信を確認できません")
            request = channel.receive_frame(deadline)
            session["request"] = request
            message = self.binding(request, context,
                pre_evidence_json=self.decode(hello)["payload"]["profileEvidenceJson"])
            require(message["type"] == "request" and message["phase"] == "BOUND", "INVALID_INPUT", "BOUNDが必要です")
            ack_frame = _reply(request, context, "ACK")
            ack = self.response(request, ack_frame)
            require(ack["type"] == "response" and ack["phase"] == "ACK", "INVALID_INPUT", "成功ACKの原文が必要です")
            self._save(token, context, revision, request, ack_frame, deadline)
            require(time.monotonic() < deadline, "START_TIMEOUT", "ACK送信前に起動期限を超過しました")
            require(channel.send_frame(ack_frame, deadline) == len(ack_frame),
                    "CONTROL_UNKNOWN", "ACK全bytesの送信を確認できません")
            require(time.monotonic() < deadline, "START_TIMEOUT", "ACK送信後に起動期限を超過しました")
            if defer_ready:
                session["acknowledged"] = True
                session["revision"] = revision
                return ack_frame
            with self.runtime._transaction(token["instanceId"]) as connection:
                row, _, _, gate = self._row(connection, token, context, revision)
                require(time.monotonic() < deadline, "START_TIMEOUT", "起動ACK確定前に期限を超過しました")
                _change(connection, row, revision, "OPEN")
                connection.execute("UPDATE instances SET state='RUNNING',pending=0 WHERE id=?", (row["id"],))
                result = {"instanceId": row["id"], "generation": row["generation"], "runId": row["run_id"],
                          "running": True, "snapshotClean": False}
                encoded = json.dumps(result)
                require(time.monotonic() < deadline, "START_TIMEOUT", "起動ACK結果の記録前に期限を超過しました")
                changed = connection.execute("UPDATE runtime_operations SET status='COMPLETED',response=? WHERE id=? AND instance=? AND command='start' AND status='PENDING' AND fingerprint=?",
                    (encoded, gate["start_operation"], row["id"], gate["start_fingerprint"]))
                require(changed.rowcount == 1, "STALE_OPERATION", "元起動予約だけを完成できます")
                deleted = connection.execute("DELETE FROM reservations WHERE operation=? AND reference=? AND instance=? AND lease=? AND epoch=?",
                    (gate["start_operation"], "artifact:" + row["artifact"], row["id"], row["lease"], row["epoch"]))
                require(deleted.rowcount == 1, "STALE_OPERATION", "元artifact予約だけを解放できます")
            require(time.monotonic() < deadline, "START_TIMEOUT", "起動ACK返却前に期限を超過しました")
            return ack_frame
        except BaseException:
            if session["checkpoint"] is not None:
                # wireの解析/保存失敗で、照合済みP起動の保全を妨げない。
                for preserve in (self._unknown_start, self._unknown_wire):
                    try:
                        preserve(session)
                    except BaseException:
                        pass
            raise
        finally:
            with self.lock:
                session["active"] = False

    def admit(self, token, *, profile_raw, launch_context, observed, context, revision, deadline,
              endpoint, verify, accept=None, advance=None):
        """元CLOSED/1のstartup枠を保持し、sessionと固定照合callbackを返す。

        verifyは(session, connection=None, memory_only=False)で元生成証拠を照合する。
        受付後のslot・原文・資源は、接続交換への引継ぎまで保持する。
        accept指定時は単発connectとGRANT交換関数を返す。GRANT完成packetはACK交換関数も保持する。
        """
        session = self._session(token, profile_raw, launch_context, observed, context)
        runtime, registry, transport = self.runtime, self.registry, self.transport

        def source(connection=None, *, memory_only=False, published=None):
            if published is None:
                verify(session, connection, memory_only=memory_only)
            else:
                verify(session, connection, memory_only=memory_only, published=published)
            require(self.runtime is runtime and self.registry is registry and self.transport is transport
                    and self.sessions.get(token['instanceId']) is session,
                    'PROOF_MISMATCH', '元startup枠の保持先が変更されました')

        try:
            self._prepare(session, revision, deadline, endpoint, bound=source)
        finally:
            session['active'] = False
        objects = tuple(session[k] for k in ('token','context','launch_context','observed','origin','checkpoint','endpoint'))
        expected = deepcopy({k:v for k,v in session.items() if k != 'endpoint'})
        accepted = None
        connecting = False
        granting = grant_saved = False
        grant_raw = None
        granted = bound = None
        acknowledging = ack_saved = False
        ack_raw = None

        def memory():
            source(memory_only=True)
            require(all(session[k] is obj for k,obj in zip(
                        ('token','context','launch_context','observed','origin','checkpoint','endpoint'),objects))
                    and all(session[k] == value for k,value in expected.items() if k != 'connection')
                    and session['connection'] is (accepted[0] if accepted is not None else None)
                    and (accepted is None or session['connection'] is endpoint.connection)
                    and session.keys() == expected.keys() | {'endpoint'},
                    'PROOF_MISMATCH', 'startup準備の完成証拠が変更されました')
            require(time.monotonic() < deadline, 'START_TIMEOUT', 'startup準備の最終比較後に期限を超過しました')

        def check(*, memory_only=False, published=None):
            if not memory_only:
                source(published=published)
                with runtime._transaction(token['instanceId'], read_only=True) as connection:
                    source(connection, published=published)
                    self._row(connection, session['token'], session['context'], revision, published)
                    if grant_saved:
                        require(operations.readback(connection, token['instanceId'], session['hello']) == grant_raw,
                                'PROOF_MISMATCH', '元HELLO/GRANTの保存原文が変更されました')
                    if ack_saved:
                        require(operations.readback(connection, token['instanceId'], bound[0]) == ack_raw,
                                'PROOF_MISMATCH', '元BOUND/ACKの保存原文が変更されました')
                    memory()
            memory()

        check()

        def connect():
            nonlocal accepted, connecting
            require(accept is not None and not connecting, 'CONTROL_BUSY', '元startup接続は一度だけ取得します')
            check()
            connecting = True
            accepted = accept(session['context']['owner'], deadline, check)
            session['connection'] = accepted[0]
            check()
            return accepted

        def saving(connection):
            source(connection)
            memory()
            if granted is not None:
                granted[2](memory_only=True)

        def grant_start():
            nonlocal granting, grant_saved, grant_raw, granted
            require(accepted is not None and not granting, 'CONTROL_BUSY', '元接続のGRANTは一度だけ送信します')
            granting = True
            try:
                check()
                received = accepted[2](None, deadline, check)
                hello = received[0]
                session['request'] = session['hello'] = hello
                expected['request'] = expected['hello'] = hello
                grant_raw = _reply(hello, context, 'GRANT')
                self.grant(hello, grant_raw, context)
                session['grant'] = expected['grant'] = grant_raw

                check()
                self._save(token, context, revision, hello, grant_raw, deadline, verify=saving)
                grant_saved = True
                check()
                phase = hello, grant_raw
                issuing = False

                def issued():
                    nonlocal issuing
                    if not issuing:
                        if advance is not None:
                            advance('grant', phase)
                        issuing = True

                sent = accepted[2](grant_raw, deadline, check, issued=issued)
                require(sent[0] == len(grant_raw), 'CONTROL_UNKNOWN', 'GRANT全bytesの送信が不明です')

                def finished(*, memory_only=False, published=None):
                    check(memory_only=memory_only, published=published)
                    received[1]()
                    sent[1]()
                    require(session['hello'] is hello and session['request'] is (bound[0] if bound is not None else hello)
                            and session['grant'] is grant_raw,
                            'PROOF_MISMATCH', '元HELLO/GRANTの保持原文が変更されました')
                    require(time.monotonic() < deadline, 'START_TIMEOUT', 'GRANT完成証拠の返却期限を超過しました')

                finished()
                granted = hello, grant_raw, finished, acknowledge_start, phase
                return granted
            except BaseException:
                accepted[0].closing = accepted[0].handoff_failed = True
                raise

        def acknowledge_start():
            nonlocal acknowledging, bound, ack_saved, ack_raw
            require(granted is not None and not acknowledging,
                    'CONTROL_BUSY', '元GRANTのBOUND/ACKを一度だけ交換します')
            acknowledging = True
            try:
                granted[2]()
                bound = accepted[2](None, deadline, granted[2])
                request = bound[0]
                session['request'] = expected['request'] = request
                message = self.binding(request, context,
                    pre_evidence_json=self.decode(granted[0])['payload']['profileEvidenceJson'])
                require(message['type'] == 'request' and message['phase'] == 'BOUND',
                        'INVALID_INPUT', '元GRANTに対応するBOUNDが必要です')
                if advance is not None:
                    advance('bound', message)
                granted[2]()
                ack_raw = _reply(request, context, 'ACK')
                ack = self.response(request, ack_raw)
                require(ack['type'] == 'response' and ack['phase'] == 'ACK',
                        'INVALID_INPUT', '成功ACKの原文が必要です')
                session['ack'] = expected['ack'] = ack_raw
                granted[2]()
                self._save(token, context, revision, request, ack_raw, deadline, verify=saving)
                ack_saved = True
                granted[2]()
                sent = accepted[2](ack_raw, deadline, granted[2])
                require(sent[0] == len(ack_raw), 'CONTROL_UNKNOWN', 'ACK全bytesの送信が不明です')
                session['acknowledged'] = expected['acknowledged'] = True
                session['revision'] = expected['revision'] = revision

                def finished(*, memory_only=False, published=None):
                    granted[2](memory_only=memory_only, published=published)
                    bound[1]()
                    sent[1]()
                    require(session['request'] is request and bound[0] is request and session['ack'] is ack_raw,
                            'PROOF_MISMATCH', '元BOUND/ACKの保持原文が変更されました')
                    require(time.monotonic() < deadline, 'START_TIMEOUT', 'ACK完成証拠の返却期限を超過しました')

                finished()
                return request, ack_raw, finished
            except BaseException:
                accepted[0].closing = accepted[0].handoff_failed = True
                raise

        return (session, check, connect, grant_start) if accept is not None else (session, check)

    def _checkpoint(self, connection, session):
        expected, revision, descriptor_hash, nonce = session["checkpoint"]
        row = self.registry._instance(connection, expected["id"])
        self.runtime._binding(row, expected)
        gate = _admission(connection, row)
        require(gate["nonce"] == nonce and (gate["descriptor_hash"] == descriptor_hash
                or gate["descriptor_hash"] is None and gate["revision"] == revision),
                "STALE_RUN", "別descriptorの受付を変更しません")
        origin, fingerprint = session["origin"]
        operation = connection.execute("SELECT * FROM runtime_operations WHERE id=?", (origin,)).fetchone()
        require(gate["start_operation"] == origin and operation is not None
                and operation["instance"] == row["id"] and operation["command"] == "start"
                and operation["fingerprint"] == fingerprint,
                "STALE_OPERATION", "別の起動予約へ不明遷移しません")
        return row, gate, operation

    def _unknown_start(self, session):
        with self.runtime._transaction(session["token"]["instanceId"]) as connection:
            row, gate, operation = self._checkpoint(connection, session)
            if operation["status"] == "COMPLETED":
                return
            require(row["state"] == "STARTING" and row["pending"] and gate["gate"] == "CLOSED",
                    "STALE_OPERATION", "元の起動中予約だけを保全します")
            require(connection.execute("SELECT 1 FROM reservations WHERE operation=? AND reference=? AND instance=? AND lease=? AND epoch=?",
                        (operation["id"], "artifact:" + row["artifact"], row["id"], row["lease"], row["epoch"])).fetchone(),
                    "STALE_OPERATION", "元artifact予約が変更されました")
            changed = connection.execute("UPDATE runtime_operations SET status='RECOVERY_REQUIRED' WHERE id=? AND instance=? AND command='start' AND status='PENDING' AND fingerprint=?",
                (operation["id"], row["id"], operation["fingerprint"]))
            require(changed.rowcount == 1, "STALE_OPERATION", "同所有PENDINGだけを不明へ遷移します")
            _change(connection, row, gate["revision"], "BLOCKED")
            connection.execute("UPDATE instances SET state='RECOVERY_REQUIRED' WHERE id=?", (row["id"],))

    def _unknown_wire(self, session):
        if session["request"] is None:
            return
        with self.runtime._transaction(session["token"]["instanceId"]) as connection:
            row, _, _ = self._checkpoint(connection, session)
            request = session["request"]
            if operations.readback(connection, row["id"], request) is not None:
                operations.unknown(connection, row["id"], request)

    def _save(self, token, context, revision, request, response, deadline, *, verify=None):
        with self.runtime._transaction(token["instanceId"]) as connection:
            row, _, _, _ = self._row(connection, token, context, revision)
            if verify is not None:
                verify(connection)
            require(time.monotonic() < deadline, "START_TIMEOUT", "起動応答記録前に期限を超過しました")
            require(operations.reserve(connection, row["id"], request) is None,
                    "CONTROL_PENDING", "保存済み要求へ作用・応答送信を再実行しません")
            operations.complete(connection, row["id"], request, response)
            if verify is not None:
                verify(connection)

    def readback(self, token, *, deadline):
        with self.lock:
            session = self.sessions.get(token["instanceId"])
            require(session is not None and session["connection"] is not None
                    and type(token["epoch"]) is int and token == session["token"],
                    "STALE_RUN", "保持した同じP sessionのtokenが必要です")
            require(not session["active"], "CONTROL_BUSY", "startup/読戻し中のframeを先取りしません")
            session["active"] = True
        try:
            channel = session["connection"]
            request = channel.receive_frame(deadline)
            context = session["context"]
            message = self.binding(request, context,
                pre_evidence_json=self.decode(session["hello"])["payload"]["profileEvidenceJson"])
            require(message["type"] == "request" and message["phase"] == "BOUND", "INVALID_INPUT", "元BOUNDだけを読み戻します")
            with self.runtime._transaction(token["instanceId"], read_only=True) as connection:
                row = self.registry._instance(connection, token["instanceId"])
                gate = _admission(connection, row)
                descriptor = wire.decode_descriptor(context["descriptorJson"].encode())
                require(row["run_id"] == descriptor["runtimeRunId"] and row["lease"] == token["leaseId"]
                        and row["epoch"] == token["epoch"] and row["generation"] == token["expectedGeneration"]
                        and gate["nonce"] == descriptor["startNonce"]
                        and gate["descriptor_hash"] == wire.sha256(context["descriptorJson"].encode()),
                        "STALE_RUN", "保存ACKを別runへ返しません")
                saved = operations.readback(connection, row["id"], request)
                require(saved is not None and self.decode(saved)["type"] == "response"
                        and self.decode(saved)["phase"] == "ACK", "CONTROL_PENDING", "完成ACK原文がありません")
            require(channel.send_frame(saved, deadline) == len(saved), "CONTROL_UNKNOWN", "保存ACK全bytesの送達が不明です")
            return saved
        finally:
            with self.lock:
                session["active"] = False
