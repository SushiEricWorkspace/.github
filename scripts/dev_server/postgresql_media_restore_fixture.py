"""S3の登録媒体→公開adopt→Registryを専用PGで確認する。M認証証拠だけは明示fixture。"""

from copy import deepcopy
import json
from pathlib import Path
import shutil
import time

from .build_inputs import canonical, digest, regular_bytes
from .contracts import ROOT_FILES
from .local_ipc import make_private
from .postgresql_allocation import PostgresqlAllocation, allocation_request
from .postgresql_restore_fixture import accept_restore
from .postgresql_restore_media import RestoreMedia
from .postgresql_snapshot import verify_pg_snapshot
from .postgresql_snapshot_backend import PostgresqlSnapshotBackend
from .runtime_bundle import _files
from .snapshot_data import collect
from . import storage


def accept_media_restore(args, registry, token, source_backend, source_lookup, backend, request, raw, cap,
                         approval, sql, result, profile, protect, classpath):
    fixture = args.root / "snapshot-fixture"
    snapshot_id = "s3-source"
    path = registry.root / "snapshots" / snapshot_id
    snapshot_backend = PostgresqlSnapshotBackend(source_backend, source_lookup, digest(canonical(source_lookup)))
    shutil.copytree(fixture / "snapshot", path / "postgresql")
    for directory in (path, path / "data", path / "evidence"):
        if not directory.exists():
            directory.mkdir()
        make_private(directory, directory=True)
    for name in ROOT_FILES:
        storage.write(path / "data" / name, b"level-name=world\nlevel-seed=54\nmotd=restored snapshot\n" if name == "server.properties" else b"[]")
    inner_raw = regular_bytes(path / "postgresql/manifest.json")
    inner = json.loads(inner_raw)
    plan = inner["plan"]
    completed = regular_bytes(Path(source_lookup["binding"]["worldRoot"]) / "sushieric/run-state-v2/current.json")
    evidence = {"source-point.json": regular_bytes(fixture / "source-point.json"), "completed-point.json": completed,
        "stop-proof.json": canonical(dict(fixture="public-writer-only")),
        "save-request.json": canonical(dict(fixture="no-authenticated-M")),
        "save-response.json": canonical(dict(fixture="no-authenticated-M"))}
    for name, data in evidence.items():
        storage.write(path / "evidence" / name, data)
    storage.mkdir(path / "data/config")
    layout, _ = collect(path / "data", postgresql=True)
    operation = plan["source"]["state"]["phase"]["request"]
    manifest = dict(schemaVersion=2, snapshotId=snapshot_id, operationId=operation["operationId"],
        requestSha256=operation["requestSha256"], generation=source_lookup["binding"]["generation"],
        artifactId=backend.artifact_id, layout=layout,
        cleanStop=dict(instanceId=token["instanceId"], runId="public-writer-fixture", nonce="fixture",
                       proofHash=digest(evidence["stop-proof.json"])),
        postgresql=dict(manifestSha256=digest(inner_raw),
            planSha256=digest(regular_bytes(path / "postgresql/.snapshot-operation/plan.json")),
            capacityConfirmationSha256=digest(cap), runtime=plan["runtime"], tools=backend.tools["files"],
            database=source_backend.observe(dict(databaseName="allocation_new", ownerRole="allocation_owner",
                runtimeRole="allocation_game"), deadline=time.monotonic()+30, connected=None),
            completedStatusSha256=digest(completed)),
        files=_files(path / "data"), evidence=_files(path / "evidence"))
    for directory, dirs, names in __import__("os").walk(path):
        make_private(Path(directory), directory=True)
        for name in names:
            make_private(Path(directory) / name)
    manifest_raw = canonical(manifest)
    storage.write(path / "manifest.json", manifest_raw)
    storage.write(path / "COMPLETE", digest(manifest_raw).encode("ascii"))
    with registry.transaction() as c:
        c.execute("INSERT INTO snapshots VALUES(?,?,?,?,?)", (snapshot_id, backend.artifact_id, digest(manifest_raw),
            operation["operationId"], registry.clock()))
    backend.restore_settings["snapshotDirectory"] = str(path / "postgresql")
    shutil.copytree(args.bundle, registry.root / "artifacts" / backend.artifact_id)
    def source_check(deadline):
        return verify_pg_snapshot(path, snapshot_backend, expected_hash=digest(manifest_raw), deadline=deadline)
    source_check(time.monotonic()+120)
    def factory(b, req, mode):
        metadata = allocation_request(canonical(req))[1]
        value = json.loads(cap)
        value["operation"] = metadata
        capacity = canonical(value)
        def capacity_check(deadline):
            PostgresqlAllocation(registry, b)._capacity(capacity, digest(capacity), metadata, approval)
            b.verify_placement(approval["placements"], deadline=deadline)
        media = RestoreMedia(b, req, check_source=source_check, check_capacity=capacity_check)
        callbacks = media.callbacks()
        if mode in ("ddl", "data", "postdata"):
            restore = callbacks["restore_media"]
            def injected(receipt, deadline):
                if mode == "ddl":
                    sql("CREATE TABLE public.players(id int);", req["databaseName"])
                else:
                    privilege = "INSERT" if mode == "data" else "REFERENCES"
                    sql("SET ROLE restore_owner; ALTER DEFAULT PRIVILEGES REVOKE " + privilege + " ON TABLES FROM restore_owner;", req["databaseName"])
                return restore(receipt, deadline)
            callbacks["restore_media"] = injected
        if mode == "acl":
            permissions = callbacks["set_permissions"]
            def denied(receipt, deadline):
                b._sql("admin", "REVOKE restore_owner FROM restore_maintenance;", deadline=deadline)
                return permissions(receipt, deadline)
            callbacks["set_permissions"] = denied
        return callbacks
    def execute():
        registry.generation.configure_postgresql_restore(token["instanceId"], backend,
            profile("restore_game", request["databaseName"], "restore_game"), snapshot_backend=snapshot_backend,
            request_raw=raw, capacity_raw=cap, capacity_sha256=digest(cap), capacity_approval=approval, timeout_seconds=600)
        payload = dict(token, snapshotId=snapshot_id, artifactId=backend.artifact_id,
                       generationId=request["target"]["generation"], acceptEula=True)
        prepared = registry.execute("restore", payload, operation_id="s3-media-restore")
        final = PostgresqlAllocation(registry, backend).receipt(request["operationId"])
        generation = Path(request["worldRoot"]).parent
        assert b"level-seed=54" in regular_bytes(generation / "server.properties")
        assert b"motd=restored snapshot" in regular_bytes(generation / "server.properties")
        assert sql("SELECT count(*)||':'||max(transaction_id) FROM transactions WHERE state='COMMITTED';", request["databaseName"]) == "1:1"
        assert sql("SELECT last_value||':'||is_called FROM transactions_transaction_id_seq;", request["databaseName"]) == "42:true"
        assert sql("SELECT count(*) FROM transaction_players WHERE transaction_id=1;", request["databaseName"]) == "1"
        assert sql("SELECT count(*) FROM pg_trigger WHERE NOT tgisinternal;", request["databaseName"]) != "0"
        result["wholeMediaRestore"] = dict(prepared=prepared, sourceManifestSha256=digest(manifest_raw), sourceMFixtureOnly=True,
            committed="1:1", sequence="42:true", foreignKey=1, publicAdoptVerified=True)
        return final, prepared
    accept_restore(args, registry, token, backend, request, raw, cap, approval, sql, result, profile, protect, classpath,
                   callback_factory=factory, media_restore=execute,
                   negative_cases=() if args.media_restore_normal else ("ddl", "data", "postdata", "acl", "adopt_acl"))
