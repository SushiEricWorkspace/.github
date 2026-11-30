"""専用PGで公開正常点からS2媒体backendを受け入れる。M本人認証は代替しない。"""

from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import time
import uuid

from .build_inputs import canonical, digest
from .postgresql_backend import child_environment
from .postgresql_context import ContractError
from .postgresql_media import verify_snapshot_files, _file
from .postgresql_snapshot_backend import PostgresqlSnapshotBackend
from .postgresql_snapshot_capacity import verify_snapshot_capacity
from . import storage


def accept_snapshot(args, backend, lookup, pg_capacity, approval, sql, result, resource_gate):
    snapshot = PostgresqlSnapshotBackend(backend, lookup, digest(canonical(lookup)))
    runtime = snapshot.runtime(time.monotonic() + 30)
    root = args.root / "s2-media"
    storage.mkdir(root)
    world, shop = Path(lookup["binding"]["worldRoot"]), Path(lookup["shop"]["root"])
    current = world / "sushieric/run-state-v2/current.json"
    source_db = sql("SELECT row_to_json(x) FROM (SELECT * FROM database_identity) x;", "allocation_new")
    catalog = sql("SELECT oid FROM pg_database WHERE datname='allocation_new';")
    operation = dict(purpose="SNAPSHOT", operationId=str(uuid.uuid4()), requestSha256=digest(b"S2 dedicated capture"),
        target={k: lookup["binding"][k] for k in ("deploymentUuid", "databaseUuid", "worldUuid", "generation")}, snapshotSha256=None)
    capacity = deepcopy(pg_capacity)
    capacity["operation"] = operation
    from .postgresql_capacity import measure_volume
    value = dict(format=1, postgresql=capacity, media=dict(path=str(root), measurement=measure_volume(root),
        estimates=dict(fileBytes=10000000, archiveBytes=30000000, concurrentBytes=0, marginBytes=10000000)))
    cap = canonical(value)
    storage.write(root / "capacity.json", cap)
    def check_capacity(size):
        verify_snapshot_capacity(cap, digest(cap), operation=operation, media_root=root, minimum_file_bytes=size,
            now_ms=int(time.time()*1000), approval=approval)
    check_capacity(0)
    probe_settings = root / "probe-settings.json"
    storage.write(probe_settings, canonical(lookup))
    probe_tmp = root / "probe-tmp"
    storage.mkdir(probe_tmp)
    from .postgresql_native import NATIVE
    native = backend.session_source.parent.parent / NATIVE
    probe = [str(backend.java), "-Djna.boot.library.path=" + str(native.parent), "-Djna.nosys=true",
        "-Djna.noclasspath=true", "-Djava.io.tmpdir=" + str(probe_tmp), "-cp", os.pathsep.join(map(str, backend.classpath)),
        "--source", "21", str(backend.session_source.with_name("PostgresRuntimeCli.java")), "probe", str(probe_settings)]
    def run_probe():
        resource_gate()
        return subprocess.run(probe, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=child_environment(backend.java.parent), timeout=30,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    baseline = run_probe()
    assert baseline.returncode == 0 and json.loads(baseline.stdout) == json.loads(current.read_bytes()), "probe正常起動が必要です"
    media = root / "complete"
    storage.mkdir(media)
    expected = current.read_bytes()
    resource_gate()
    with snapshot.session(media, expected, operation["operationId"], operation["requestSha256"], runtime,
                          deadline=time.monotonic()+180) as (plan, plan_hash):
        verify_snapshot_files(world, shop, plan)
        source = snapshot.process
        assert source.poll() is None
        (root / "helper-pid.json").write_bytes(canonical(dict(pid=source.pid)))
        check_capacity(sum(item.get("bytes", 0) for files in (plan["worldFiles"], plan["shopFiles"]) for item in files.values()))
        assert sql("SELECT count(*) FROM pg_stat_activity WHERE datname='allocation_new' AND state LIKE 'idle in transaction%';") == "0"
        live_db = json.loads(sql("SELECT row_to_json(x) FROM (SELECT * FROM database_identity) x;", "allocation_new"))
        assert live_db["fenced"] is True and live_db["revision"] == plan["database"]["revision"]
        assert str(live_db["save_marker"]) == plan["database"]["marker"]["uuid"]
        assert live_db["saved_revision"] == plan["database"]["marker"]["revision"]
        result["snapshotNoLongTransaction"] = True
        result["snapshotDatabasePoint"] = dict(oid=catalog, identity=live_db)
        # 本人がOS lockを保持している間、別の公開所有probeが拒否されることを確認する。
        blocked = run_probe()
        assert blocked.returncode == 3 and blocked.stdout == b"", "snapshot本人以外がworld lockを取得しました"
        result["snapshotOsLockExclusive"] = True
        for name, origin, entries in (("world", world, plan["worldFiles"]), ("shop_data", shop, plan["shopFiles"])):
            target = media / name
            storage.mkdir(target)
            for relative, item in sorted(entries.items()):
                snapshot.check(time.monotonic()+10)
                if item["type"] == "directory": storage.mkdir(target / relative)
                else: storage.copy(origin / relative, target / relative)
        check_capacity(sum(item.get("bytes", 0) for files in (plan["worldFiles"], plan["shopFiles"]) for item in files.values()))
        proof = snapshot.archive(media, deadline=time.monotonic()+60)
        raw, completed_raw = snapshot.complete(digest(canonical(proof)), deadline=time.monotonic()+60)
        manifest = json.loads(raw)
        assert manifest["dumpSha256"] == proof["sha256"] and manifest["dumpBytes"] == proof["bytes"]
        assert json.loads(completed_raw)["phase"]["type"] == "maintenance_complete"
        result["snapshotCapture"] = dict(sha256=digest(raw), planSha256=plan_hash, dump=proof, completedSha256=digest(completed_raw))
    assert source.poll() == 0
    resource_gate()
    snapshot.verify(media, digest(raw), runtime, deadline=time.monotonic()+60)
    result["snapshotCompleteVerified"] = True
    assert sql("SELECT oid FROM pg_database WHERE datname='allocation_new';") == catalog
    assert sql("SELECT NOT has_database_privilege('allocation_game','allocation_new','CONNECT');") == "t"
    saved_db = json.loads(source_db)
    after_db = json.loads(sql("SELECT row_to_json(x) FROM (SELECT * FROM database_identity) x;", "allocation_new"))
    assert all(after_db[k] == saved_db[k] for k in ("deployment_uuid", "database_uuid", "world_uuid", "generation_uuid"))
    assert after_db == live_db and after_db["fenced"] is True
    result["snapshotDatabaseAfter"] = after_db
    # 破損dumpは元媒体へ戻さず、別の専用コピーだけを改変する。
    from .backup_verification import copy_verified_tree
    broken = root / "broken"
    copy_verified_tree(media, broken)
    (broken / "database.dump").write_bytes(b"PGDMP-corrupt")
    resource_gate()
    try: snapshot.verify(broken, digest(raw), runtime, deadline=time.monotonic()+60)
    except ContractError: result["corruptDumpRejectedRetained"] = True
    else: raise RuntimeError("破損dumpを受理しました")
    # 別DBの接続先を用いる要求は独立profile照合で作用前拒否する。
    wrong = deepcopy(lookup)
    wrong["connection"]["database"] = "postgres"
    try: PostgresqlSnapshotBackend(backend, wrong, digest(canonical(wrong)))
    except ContractError: result["wrongDatabaseRejectedBeforeAction"] = True
    else: raise RuntimeError("別DBを承認しました")
    # 容量負例は専用measurement fake。元媒体・DBを変更しない。
    low = dict(approval, measure=lambda path: dict(measure_volume(path), freeBytes=0))
    try:
        verify_snapshot_capacity(cap, digest(cap), operation=operation, media_root=root, minimum_file_bytes=0,
            now_ms=int(time.time()*1000), approval=low)
    except ContractError: result["snapshotCapacityRejectedWithFake"] = True
    else: raise RuntimeError("不足容量を受理しました")
    # 公開writerを保持し、liveとdirtyを同じ起動エラーで代替しない。
    source_file = Path(__file__).with_name("PostgresSnapshotWriterFixture.java")
    settings = backend.settings_root / "s2-writer.json"
    storage.write(settings, canonical(lookup))
    resource_gate()
    writer = subprocess.Popen([str(backend.java), "-cp", os.pathsep.join(map(str, backend.classpath)),
        "--source", "21", str(source_file), str(settings)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, env=child_environment(backend.java.parent),
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    try:
        from queue import Queue, Empty
        from threading import Thread
        ready = Queue()
        reader = Thread(target=lambda: ready.put(writer.stdout.readline(64)), daemon=True)
        reader.start()
        try: line = ready.get(timeout=60)
        except Empty: raise TimeoutError("専用writerの受付期限超過") from None
        assert line in (b"LIVE\n", b"LIVE\r\n") and writer.poll() is None, "writer本人の実起動が必要です"
        for mode in ("live", "dirty"):
            if mode == "dirty":
                writer.stdin.write(b"dirty\n")
                writer.stdin.flush()
                assert writer.wait(timeout=30) == 0
            target = root / ("rejected-" + mode)
            storage.mkdir(target)
            point = current.read_bytes()
            assert json.loads(point)["phase"]["type"] == "game_dirty"
            resource_gate()
            try:
                with snapshot.session(target, point, str(uuid.uuid4()), digest(mode.encode()), runtime,
                                      deadline=time.monotonic()+60):
                    raise RuntimeError("live/dirtyを受理しました")
            except ContractError:
                assert current.read_bytes() == point
                assert not (target / "manifest.json").exists()
                result[mode + "SnapshotRejectedRetained"] = True
    finally:
        try:
            if writer.poll() is None:
                writer.stdin.close()
                try: writer.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    writer.kill()
                    writer.wait()
        finally:
            writer.stdin.close()
            writer.stdout.close()
            reader.join(timeout=1)
    assert writer.poll() == 0 and source.poll() == 0
    result["snapshotFixtureOnly"] = True
    result["snapshotProcessReaped"] = True
    result["snapshotProcessPids"] = [source.pid, writer.pid]
    print("S2実PG: 公開maintenance/OS lock・全custom dump・媒体検証・破損/誤DB/live/dirty拒否: 成功", flush=True)
