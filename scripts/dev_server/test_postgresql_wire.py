"""固定ModのPG wire3原文とP相関を両OSで検証する。native本人認証は別受入。"""

from copy import deepcopy
import json
import unittest
from unittest.mock import patch

from . import mod_control_wire as wire
from .test_mod_control_wire_v3 import frame
from .test_postgresql_context import vectors


class PostgresqlWireTests(unittest.TestCase):
    def setUp(self):
        # 公開vectorの合成hashを使う。実固定native承認の検査はtest_postgresql_nativeで行う。
        mock = patch("dev_server.postgresql_native.require_jna")
        mock.start()
        self.addCleanup(mock.stop)

    def test_fixed_vectors_and_same_binding(self):
        value = vectors()
        for session in value["sessions"]:
            context = {k:v for k,v in value["contexts"][session["contextId"]].items()
                       if k in {"descriptorJson", "owner", "management", "expectedEvidence"}}
            pre = None
            for pair in session["pairs"]:
                request, response = (bytes.fromhex(pair[k]["frameHex"]) for k in ("request", "response"))
                with self.subTest(system=session["contextId"], phase=pair["name"]):
                    message = wire.decode_frame_v3(request)
                    wire.correlate_response_v3(request, response)
                    if message["phase"] == "HELLO":
                        pre = message["payload"]["profileEvidenceJson"]
                        wire.correlate_grant_v3(request, response, context)
                    else:
                        wire.correlate_binding_v3(request, context, pre_evidence_json=pre)
                    for old in (wire.decode_frame, wire.decode_frame_v2):
                        with self.assertRaises(ValueError): old(request)

    def test_legacy_binding_rejects_pg_stop_block_downgrade(self):
        value = vectors()
        for session in value["sessions"]:
            context = {k:v for k,v in value["contexts"][session["contextId"]].items()
                       if k in {"descriptorJson", "owner", "management", "expectedEvidence"}}
            pair = next(p for p in session["pairs"] if p["name"] == "STOP_BLOCK")
            original = bytes.fromhex(pair["request"]["frameHex"])
            message = wire.decode_frame_v3(original)
            with self.subTest(system=session["contextId"]):
                self.assertEqual("STOP_BLOCK", wire.correlate_binding_v3(original, context)["phase"])
                message["version"] = 1
                downgraded = frame(message)
                self.assertEqual("STOP_BLOCK", wire.decode_frame(downgraded)["phase"])
                with self.assertRaisesRegex(ValueError, "PG承認にはwire3"):
                    wire.correlate_binding(downgraded, context["descriptorJson"].encode(),
                        owner=context["owner"], management=context["management"])

    def test_other_database_owner_and_save_point_are_rejected(self):
        value = vectors()
        context = {k:v for k,v in value["contexts"]["Windows"].items()
                   if k in {"descriptorJson", "owner", "management", "expectedEvidence"}}
        original = wire.decode_frame_v3(bytes.fromhex(value["sessions"][0]["pairs"][-1]["request"]["frameHex"]))
        for mode in ("binding", "run", "fence", "epoch", "revision", "marker"):
            message = deepcopy(original)
            requested = json.loads(message["payload"]["requestJson"])
            request = requested["request"]
            if mode == "binding": request["binding"]["databaseUuid"] = "00000000-0000-0000-0000-000000000099"
            if mode == "run": request["runUuid"] = "00000000-0000-0000-0000-000000000099"
            if mode == "fence": request["database"]["fenced"] = True
            if mode == "epoch": request["database"]["owner"]["epoch"] += 1
            if mode == "revision": request["database"]["revision"] = 0
            if mode == "marker": request["database"]["marker"] = None
            raw = json.dumps(requested, separators=(",", ":"))
            message["payload"].update(requestJson=raw, requestSha256=wire.sha256(raw.encode()))
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                wire.correlate_binding_v3(frame(message), context)


    def check_evidence(self, context_id, checkpoint, evidence, *, context_change=None):
        value = vectors()
        context = {k:v for k,v in value["contexts"][context_id].items()
                   if k in {"descriptorJson", "owner", "management", "expectedEvidence"}}
        session = next(s for s in value["sessions"] if s["contextId"] == context_id)
        pre = wire.decode_frame_v3(bytes.fromhex(session["pairs"][0]["request"]["frameHex"]))
        pair = next(p for p in session["pairs"] if p["name"] == ("HELLO" if checkpoint == "PRE_ADMISSION" else "BOUND"))
        request = wire.decode_frame_v3(bytes.fromhex(pair["request"]["frameHex"]))
        raw = json.dumps(evidence, separators=(",", ":"))
        request["payload"].update(profileEvidenceJson=raw, profileEvidenceSha256=wire.sha256(raw.encode()))
        if context_change is not None:
            context_change(context)
        if checkpoint == "PRE_ADMISSION":
            response = wire.decode_frame_v3(bytes.fromhex(pair["response"]["frameHex"]))
            response["payload"]["requestBodySha256"] = wire.sha256(frame(request)[4:])
            response["payload"]["profileEvidenceSha256"] = request["payload"]["profileEvidenceSha256"]
            return wire.correlate_grant_v3(frame(request), frame(response), context)
        return wire.correlate_binding_v3(frame(request), context,
            pre_evidence_json=pre["payload"]["profileEvidenceJson"])

    def test_fixed_native_allowlist_rejections(self):
        value = vectors()
        self.assertEqual(4, len(value["nativeAllowlistRejections"]))
        for item in value["nativeAllowlistRejections"]:
            with self.subTest(system=item["contextId"], checkpoint=item["checkpoint"]), self.assertRaisesRegex(ValueError, "native証拠"):
                self.check_evidence(item["contextId"], item["checkpoint"], json.loads(item["evidenceJson"]))

    def test_empty_duplicates_and_changed_native_fields_are_rejected(self):
        value = vectors()
        for session in value["sessions"]:
            for checkpoint, name in (("PRE_ADMISSION", "HELLO"), ("BOUND", "BOUND")):
                pair = next(p for p in session["pairs"] if p["name"] == name)
                original = json.loads(wire.decode_frame_v3(bytes.fromhex(pair["request"]["frameHex"]))["payload"]["profileEvidenceJson"])
                for mode in ("empty", "duplicate", "id", "origin", "identity", "expected-duplicate"):
                    evidence = deepcopy(original)
                    change = None
                    if mode == "empty": evidence["nativeSources"] = []
                    elif mode == "duplicate": evidence["nativeSources"].append(deepcopy(evidence["nativeSources"][0]))
                    elif mode == "id": evidence["nativeSources"][0]["id"] = "unexpected"
                    elif mode == "origin": evidence["nativeSources"][0]["origin"] += "-other"
                    elif mode == "identity":
                        identity = evidence["nativeSources"][0]["identity"]
                        field = "sha256" if identity["kind"] == "FILE" else "imageUuid"
                        identity[field] = "0" * 64 if field == "sha256" else "00000000-0000-0000-0000-000000000099"
                    else:
                        def change(context):
                            sources = context["expectedEvidence"]["nativeSources"]
                            sources.append(deepcopy(sources[0]))
                    with self.subTest(system=session["contextId"], checkpoint=checkpoint, mode=mode), self.assertRaises(ValueError):
                        self.check_evidence(session["contextId"], checkpoint, evidence, context_change=change)

    def test_other_inventory_fields_remain_exact_at_both_checkpoints(self):
        value = vectors()
        for checkpoint, name in (("PRE_ADMISSION", "HELLO"), ("BOUND", "BOUND")):
            pair = next(p for p in value["sessions"][0]["pairs"] if p["name"] == name)
            original = json.loads(wire.decode_frame_v3(bytes.fromhex(pair["request"]["frameHex"]))["payload"]["profileEvidenceJson"])
            changes = (
                lambda e: e["platform"].update(osBuild="different"),
                lambda e: e["jdk"].update(version="different"),
                lambda e: e.update(profileSha256="f" * 64),
                lambda e: e["codeSources"][0].update(origin="different"),
                lambda e: e["mods"][0].update(version="different"),
            )
            for change in changes:
                evidence = deepcopy(original);change(evidence)
                with self.subTest(checkpoint=checkpoint, change=change), self.assertRaises(ValueError):
                    self.check_evidence(value["sessions"][0]["contextId"], checkpoint, evidence)

if __name__ == "__main__": unittest.main()
