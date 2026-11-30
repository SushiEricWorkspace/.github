"""S3専用PGの実受入。指定した新規fixtureだけを作り、正常停止して保持する。"""

import argparse
from copy import deepcopy
import ctypes
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import time
import uuid
import zipfile
from queue import Queue, Empty
from threading import Thread

from dev_server.build_inputs import canonical, digest
from dev_server.database_adapter import _archive
from dev_server.fixtures import contract_documents
from dev_server.local_ipc import make_private
from dev_server.postgresql_allocation import PostgresqlAllocation
from dev_server.postgresql_backend import PostgresqlBackend, child_environment
from dev_server.postgresql_capacity import ESTIMATES, measure_volume
from dev_server.postgresql_bundle import INPUTS_SHA256
from dev_server.registry import initialize, Registry


def resource_check():
    memory = int(subprocess.check_output(["powershell", "-NoProfile", "-Command",
        "(Get-CimInstance Win32_OperatingSystem).FreePhysicalMemory"])) * 1024 / 2**30
    free = shutil.disk_usage("C:/").free / 2**30
    print("RAM GiB: %.6f; C free GiB: %.6f" % (memory, free), flush=True)
    if memory < 24.0 or free < 100.0:
        raise RuntimeError("専用PGの資源条件が不足しています")


def run(args):
    resource_check()
    root = args.root.absolute()
    if root.exists(): raise RuntimeError("既存fixture rootを再使用しません")
    if args.port in {26335, 26336, 26345, 26346, 26350, 26351, *range(25770, 25780)}:
        raise RuntimeError("禁止portです")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", args.port))
    root.mkdir(parents=True)
    make_private(root, directory=True)
    tool_lock = json.loads(args.pg_lock.read_bytes())
    if digest(args.pg_archive.read_bytes()) != tool_lock["sha256"]:
        raise RuntimeError("PG binary archiveの固定hash不一致")
    with zipfile.ZipFile(args.pg_archive) as archive:
        if args.prepared_tools is None:
            for name in archive.namelist():
                target = root / "tools" / name
                if not target.resolve().is_relative_to((root / "tools").resolve()): raise RuntimeError("不正な配布path")
            archive.extractall(root / "tools")
            pg_tools = root / "tools/pgsql"
        else:
            pg_tools = args.prepared_tools.resolve(strict=True)
            if not pg_tools.is_relative_to(root.parent): raise RuntimeError("自己task外の展開物を再使用しません")
            for entry in archive.infolist():
                if not entry.is_dir() and entry.filename.startswith(("pgsql/bin/", "pgsql/lib/", "pgsql/share/")):
                    file = pg_tools / entry.filename[len("pgsql/"):]
                    if digest(file.read_bytes()) != digest(archive.read(entry)):
                        raise RuntimeError("自己task展開物と固定archiveが一致しません")
    binary = pg_tools / "bin"
    tools = dict(directory=str(binary), files={p.name: digest(p.read_bytes()) for p in binary.iterdir()
                                             if p.suffix.lower() in {".exe", ".dll"}})
    pin = args.release_inputs.read_bytes().replace(b"\r\n", b"\n")
    if digest(pin) != INPUTS_SHA256: raise RuntimeError("固定Mod正本hash不一致")
    release = json.loads(pin)
    if digest(args.host_archive.read_bytes()) != release["host"]["sha256"]["-runtime.zip"]:
        raise RuntimeError("正式Host archive hash不一致")
    distribution = root / "host"
    for name, raw in _archive(args.host_archive.read_bytes(), postgresql=True).items():
        target = distribution / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
    jars = sorted((distribution / "lib").glob("*.jar"))
    own = [p for p in jars if digest(p.read_bytes()) == release["dataModel"]["sha256"][".jar"]]
    if len(own) != 1: raise RuntimeError("正式Data JARが一意ではありません")
    classpath = [own[0], *[p for p in jars if p != own[0]]]
    host_files = {str(p): digest(p.read_bytes()) for p in [args.java, *classpath]}
    artifact_id = digest(args.host_archive.read_bytes())
    if args.bundle is not None:
        from dev_server.runtime_bundle import verify_bundle
        manifest = verify_bundle(args.bundle)
        artifact_id = manifest["artifactId"]
        args.java = args.bundle / "jdk/bin/java.exe"
        from dev_server.database_adapter import verify_host_adapter
        adapter = verify_host_adapter(args.bundle)
        classpath = [args.bundle / name for name in adapter["classpath"]]
        selected = [args.java, *classpath, args.bundle / "adapter/PostgresAllocationSession.java",
                    args.bundle / "adapter/PostgresRuntimeCli.java"]
        if (args.bundle / "adapter/PostgresSnapshotSession.java").exists():
            selected.append(args.bundle / "adapter/PostgresSnapshotSession.java")
        host_files = {str(p): digest(p.read_bytes()) for p in selected}
    print("固定PG bin/lib/shareと正式Host入力: 照合済み", flush=True)
    vault = root / "vault"
    vault.mkdir()
    make_private(vault, directory=True)
    settings = root / "settings"
    settings.mkdir()
    make_private(settings, directory=True)
    passwords = {name: "fixture_" + secrets.token_hex(16) for name in
                 ("bootstrap", "admin", "maintenance", "game", "restore", "restore_game", "failure")}
    def protect(path, raw):
        path.write_bytes(raw)
        make_private(path)
        return path
    password_file = protect(vault / "init-password", passwords["bootstrap"].encode())
    data = root / "data"
    env = child_environment(binary)
    control_number = 0
    def command(argv, **kwargs):
        nonlocal control_number
        control_number += 1
        log = root / ("control-%d.log" % control_number)
        # Windowsのpg_ctlからserverへ継承されるstdioをPIPEにしない。
        with log.open("xb") as output:
            result = subprocess.run(list(map(str, argv)), env=env, stdout=output, stderr=output,
                                    timeout=90, creationflags=subprocess.CREATE_NO_WINDOW, **kwargs)
        if result.returncode: raise RuntimeError("専用PG fixtureコマンドが失敗しました: " + Path(str(argv[0])).name)
        return log.read_bytes()
    resource_check()
    command([binary / "initdb.exe", "-D", data, "-U", "fixture_bootstrap", "--auth=scram-sha-256",
             "--encoding=UTF8", "--locale=C", "--pwfile", password_file])
    bootstrap_pass = protect(vault / "bootstrap.pass", ("127.0.0.1:%d:*:fixture_bootstrap:%s\n" % (args.port, passwords["bootstrap"])).encode())
    started = False
    process_handle = None
    result_record = {}
    try:
        resource_check()
        command([binary / "pg_ctl.exe", "-D", data, "-l", root / "cluster.log", "-w", "-t", "30", "start",
                 "-o", "-h 127.0.0.1 -p " + str(args.port) + " -c log_min_error_statement=panic -c log_statement=none"])
        started = True
        pid = int((data / "postmaster.pid").read_text().splitlines()[0])
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel.OpenProcess.restype = ctypes.c_void_p
        kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        process_handle = kernel.OpenProcess(0x100000, False, pid)
        if not process_handle: raise RuntimeError("自己PGの終了監視handleを取得できません")
        def bootstrap(sql, database="postgres"):
            process_env = dict(env, PGPASSFILE=str(bootstrap_pass), PGSSLMODE="disable")
            result = subprocess.run([str(binary / "psql.exe"), "-X", "-w", "-qAt", "-v", "ON_ERROR_STOP=1",
                "-h", "127.0.0.1", "-p", str(args.port), "-U", "fixture_bootstrap", "-d", database],
                input=sql.encode(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30, env=process_env,
                creationflags=subprocess.CREATE_NO_WINDOW)
            if result.returncode: raise RuntimeError("専用fixtureの初期設定/観測に失敗しました")
            return result.stdout.decode().strip()
        bootstrap(f"""REVOKE CONNECT ON DATABASE postgres FROM PUBLIC;
          CREATE ROLE allocation_owner NOLOGIN;
          CREATE ROLE allocation_admin LOGIN CREATEDB PASSWORD '{passwords['admin']}';
          CREATE ROLE allocation_maintenance LOGIN PASSWORD '{passwords['maintenance']}';
          CREATE ROLE allocation_game LOGIN PASSWORD '{passwords['game']}';
          CREATE ROLE restore_owner NOLOGIN;
          CREATE ROLE restore_maintenance LOGIN PASSWORD '{passwords['restore']}';
          CREATE ROLE restore_game LOGIN PASSWORD '{passwords['restore_game']}';
          CREATE ROLE failure_owner NOLOGIN;
          CREATE ROLE failure_maintenance LOGIN PASSWORD '{passwords['failure']}';
          CREATE ROLE failure_game LOGIN;
          GRANT allocation_owner TO allocation_admin WITH ADMIN TRUE, INHERIT FALSE, SET TRUE;
          GRANT restore_owner,failure_owner TO allocation_admin WITH ADMIN TRUE, INHERIT FALSE, SET TRUE;
          GRANT CREATE ON TABLESPACE pg_default TO allocation_admin;
          GRANT pg_read_all_settings TO allocation_admin;
          GRANT EXECUTE ON FUNCTION pg_control_system() TO allocation_admin;
          GRANT CONNECT ON DATABASE postgres TO allocation_admin;
          SET ROLE allocation_admin;
          GRANT allocation_owner TO allocation_maintenance WITH INHERIT FALSE, SET TRUE;
          GRANT restore_owner TO restore_maintenance WITH INHERIT FALSE, SET TRUE;
          GRANT failure_owner TO failure_maintenance WITH INHERIT FALSE, SET TRUE;
          RESET ROLE;""")
        manager = root / "management"
        inventory = contract_documents("smoke-v1")[0]["inventory"]
        inventory["managementRoot"] = str(manager)
        inventory["backup"]["destination"] = str(root / "backup")
        for index, instance in enumerate(inventory["instances"]):
            instance["ports"] = {name: 26500 + index * 3 + offset for offset, name in enumerate(instance["ports"])}
        initialize(inventory, operation_id="s3-fixture-init")
        registry = Registry(manager)
        lease = registry.execute("acquire", dict(instanceId="persistent-01", owner="s3-fixture", ttlSeconds=3600), operation_id="fixture-acquire")
        token = dict(instanceId="persistent-01", leaseId=lease["leaseId"], epoch=lease["epoch"], expectedGeneration=None)
        def profile(role, database, password_key):
            secret = protect(vault / (password_key + ".secret"), passwords[password_key].encode())
            passfile = protect(vault / (password_key + ".pass"),
                ("127.0.0.1:%d:%s:%s:%s\n" % (args.port, database, role, passwords[password_key])).encode())
            return dict(connection=dict(host="127.0.0.1", port=str(args.port), database=database, role=role,
                sslMode="disable", connectTimeoutSeconds="5", socketTimeoutSeconds="15"),
                secretRoot=str(vault), secretFile=str(secret), passfile=str(passfile))
        profiles = dict(admin=profile("allocation_admin", "postgres", "admin"),
                        maintenance=profile("allocation_maintenance", "allocation_new", "maintenance"))
        backend = PostgresqlBackend(artifact_id=artifact_id, tools=tools, profiles=profiles,
            java=args.java, classpath=classpath, host_files=host_files, settings_root=settings,
            data_roots=[manager, data, distribution], connection_reference="fixture", owner_role="allocation_owner",
            runtime_role="allocation_game", model_runtime=dict(gav=release["dataModel"]["coordinate"], sha256=release["dataModel"]["sha256"][".jar"]),
            session_source=args.bundle / "adapter/PostgresAllocationSession.java" if args.bundle else None)
        control = PostgresqlAllocation(registry, backend)
        target = {name: str(uuid.uuid4()) for name in ("deploymentUuid", "databaseUuid", "worldUuid", "generation")}
        request = dict(format=1, purpose="NEW_GAME", operationId=str(uuid.uuid4()), target=target, snapshotSha256=None,
            databaseName="allocation_new", ownerRole="allocation_owner", maintenanceRole="allocation_maintenance",
            runtimeRole="allocation_game", worldRoot=str(manager / "instances/persistent-01/generations" / target["generation"] / "world"),
            ownershipDirectory=str(manager / "ownership"), artifactId=backend.artifact_id)
        raw = canonical(request)
        metadata = {key: request[key] for key in ("purpose", "operationId", "target", "snapshotSha256")}
        metadata["requestSha256"] = digest(raw)
        placements = {role: dict(path=str(path.resolve()), device=path.stat().st_dev) for role, path in
                      dict(data=data, wal=data / "pg_wal", database=data / "base").items()}
        measurement = measure_volume(data)
        estimates = dict.fromkeys(ESTIMATES, 0)
        estimates.update(dataBytes=1000000, databaseBytes=20000000, indexBytes=10000000, runtimeWalBytes=20000000, marginBytes=10000000)
        now = int(time.time() * 1000)
        concurrency = dict(mode="serialized", reference="dedicated-fixture-only")
        capacity = dict(format=1, operation=metadata, hostReference="fixture_host", clusterReference="fixture_cluster",
            placements=placements, volumes={str(measurement["device"]): dict(measurement=measurement, estimates=estimates)},
            measuredAtMs=now, expiresAtMs=now + 600000, confirmedBy="fixture-operator", retainedDatabasesIncluded=True,
            estimateMethod="expanded-database-index-wal", estimateBasis="専用小規模fixtureのみ。運用既定値ではない", concurrency=concurrency)
        approval = dict(host_reference="fixture_host", cluster_reference="fixture_cluster", placements=placements,
                        confirmed_by="fixture-operator", concurrency=concurrency, maximum_age_ms=600000)
        cap_raw = canonical(capacity)
        try:
            backend.before_create(request, deadline=time.monotonic() + 30)
        except ValueError:
            if bootstrap("SELECT has_database_privilege('allocation_game','template1','CONNECT');") != "t":
                raise RuntimeError("template DB負例の前提が成立していません")
            if bootstrap("SELECT count(*) FROM pg_database WHERE datname='allocation_new';") != "0":
                raise RuntimeError("template DB拒否時にtargetを作成しました")
            result_record["connectableTemplateRejectedBeforeCreate"] = True
        else:
            raise RuntimeError("接続可能template DBを拒否しませんでした")
        bootstrap("REVOKE CONNECT ON DATABASE template1 FROM PUBLIC;")
        with control.allocate(token, raw, cap_raw, digest(cap_raw), capacity_approval=approval, deadline=time.monotonic() + 120) as receipt:
            if receipt["data"]["status"]["state"]["phase"]["type"] != "new_game": raise RuntimeError("新規初回記録がありません")
            result_record["newGame"] = receipt
        oid = bootstrap("SELECT oid FROM pg_database WHERE datname='allocation_new';")
        try:
            with control.allocate(token, raw, cap_raw, digest(cap_raw), capacity_approval=approval, deadline=time.monotonic() + 30):
                raise AssertionError("既存targetを再使用しました")
        except (ValueError, RuntimeError):
            result_record["repeatRejected"] = True
        if oid != bootstrap("SELECT oid FROM pg_database WHERE datname='allocation_new';"): raise RuntimeError("既存DBを変更しました")
        result_record["identity"] = bootstrap("SELECT deployment_uuid||':'||database_uuid||':'||world_uuid||':'||generation_uuid FROM database_identity;", "allocation_new")
        result_record["runtimeConnectClosed"] = bootstrap("SELECT NOT has_database_privilege('allocation_game','allocation_new','CONNECT');") == "t"
        # 以下は専用fixtureだけの公開writer/snapshot受入。一般の#54媒体CLIを追加しない。
        game_profile = profile("allocation_game", "allocation_new", "game")
        bootstrap("GRANT CONNECT ON DATABASE allocation_new TO allocation_game,allocation_maintenance;")
        denied = subprocess.run([str(binary / "psql.exe"), "-X", "-w", "-qAt", "-v", "ON_ERROR_STOP=1", "-h", "127.0.0.1",
            "-p", str(args.port), "-U", "allocation_game", "-d", "allocation_new"], input=b"CREATE TABLE public.forbidden_fixture(id int);",
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15, env=backend._environment(game_profile),
            creationflags=subprocess.CREATE_NO_WINDOW)
        if denied.returncode == 0: raise RuntimeError("game roleにDDL権限があります")
        bootstrap("REVOKE CONNECT ON DATABASE allocation_new FROM allocation_game;")
        result_record["gameDdlRejected"] = True
        result_record["otherDbConnectRejected"] = bootstrap("SELECT NOT EXISTS(SELECT 1 FROM pg_database WHERE datallowconn AND has_database_privilege('allocation_game',oid,'CONNECT'));") == "t"
        if not result_record["otherDbConnectRejected"]: raise RuntimeError("templateを含む他DB CONNECTが開いています")
        source_shop = Path(request["worldRoot"]).parent / "shop_data"
        source_shop.mkdir()
        make_private(source_shop, directory=True)
        media_fixture = root / "snapshot-fixture"
        media_fixture.mkdir()
        make_private(media_fixture, directory=True)
        (media_fixture / "snapshot").mkdir()
        java_source = Path(__file__).parent / "dev_server/PostgresAllocationFixture.java"
        def java_fixture(mode, config, shop, output, capture=False):
            argv = [str(args.java), "-cp", os.pathsep.join(map(str, classpath)), "--source", "21", str(java_source),
                    mode, str(config), str(shop), str(output)]
            if capture:
                resource_check()
                version = command([binary / "pg_dump.exe", "--version"]).decode().split()[-1]
                argv += [release["dataModel"]["coordinate"], release["dataModel"]["sha256"][".jar"], version]
            with (output / "fixture-java.log").open("xb") as diagnostic:
                process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=diagnostic,
                    env=child_environment(args.java.parent), creationflags=subprocess.CREATE_NO_WINDOW)
                threads = []
                def line():
                    queue = Queue()
                    reader = Thread(target=lambda: queue.put(process.stdout.readline(1048578)), daemon=True)
                    threads.append(reader)
                    reader.start()
                    try: return queue.get(timeout=45)
                    except Empty: raise TimeoutError("公開snapshot fixtureの期限超過") from None
                try:
                    if capture:
                        if line().strip() != b"READY":
                            raise RuntimeError("公開SnapshotHostを開始できません")
                        plan = json.loads((output / "plan.json").read_bytes())
                        for names, source, destination in ((plan["worldFiles"], Path(request["worldRoot"]), output / "snapshot/world"),
                                                            (plan["shopFiles"], shop, output / "snapshot/shop_data")):
                            destination.mkdir()
                            for name, entry in names.items():
                                target_file = destination / name
                                if not target_file.resolve().is_relative_to(destination.resolve()): raise RuntimeError("fixture copy path不正")
                                if entry["type"] == "directory": target_file.mkdir(parents=True, exist_ok=True)
                                else:
                                    target_file.parent.mkdir(parents=True, exist_ok=True)
                                    shutil.copyfile(source / name, target_file)
                        dump = output / "snapshot/database.dump"
                        result = subprocess.run([str(binary / "pg_dump.exe"), "--no-password", "--format=custom", "--no-owner", "--no-privileges",
                            "--no-tablespaces", "--host=127.0.0.1", "--port=" + str(args.port), "--username=allocation_maintenance",
                            "--dbname=allocation_new", "--file=" + str(dump)], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, timeout=30, env=backend._environment(profiles["maintenance"]), creationflags=subprocess.CREATE_NO_WINDOW)
                        if result.returncode: raise RuntimeError("専用fixtureの全体pg_dumpが失敗しました")
                        evidence = canonical(dict(tool="pg_dump", version=version, exitCode=0, archiveSha256=digest(dump.read_bytes())))
                        (output / "tool-result.json").write_bytes(evidence)
                        process.stdin.write(("complete " + digest(evidence) + "\n").encode())
                        process.stdin.flush()
                        if line().strip() != b"COMPLETE": raise RuntimeError("公開SnapshotHostの完成を確認できません")
                    if process.wait(timeout=45): raise RuntimeError("公開Data fixtureが拒否しました")
                finally:
                    if process.poll() is None:
                        process.kill()
                    process.wait()
                    process.stdin.close()
                    process.stdout.close()
                    for reader in threads: reader.join(timeout=1)
        if args.restore_adopt or args.media_restore:
            bootstrap("""INSERT INTO players VALUES('00000000-0000-0000-0000-000000000148');
              INSERT INTO transactions(request_id,request_sha256,occurred_at_epoch_second,occurred_at_nano,kind,state)
                VALUES('00000000-0000-0000-0000-000000000148',repeat('a',64),1,0,'MONEY','PREPARED');
              INSERT INTO transaction_players(transaction_id,player_uuid,player_name)
                VALUES(1,'00000000-0000-0000-0000-000000000148','fixture');
              INSERT INTO money_entries VALUES(1,'00000000-0000-0000-0000-000000000148','ADMIN_ADD',1,false,1);
              UPDATE transactions SET state='COMMITTED' WHERE transaction_id=1;
              SELECT setval('transactions_transaction_id_seq',42,true);""", "allocation_new")
        java_fixture("snapshot", settings / (request["operationId"] + "-prepare.json"), source_shop, media_fixture, True)
        print("公開writer正常点→公開SnapshotHost＋実pg_dumpのsnapshot: 成功", flush=True)
        snapshot_hash = (media_fixture / "snapshot.sha256").read_text()
        source_lookup = json.loads((media_fixture / "lookup.json").read_bytes())
        if args.snapshot_media:
            from dev_server.postgresql_snapshot_fixture import accept_snapshot
            accept_snapshot(args, backend, source_lookup, capacity, approval, bootstrap, result_record, resource_check)
            (root / "acceptance.json").write_bytes(canonical(result_record))
            return
        failure = json.loads((media_fixture / "failure.json").read_bytes())
        restore_request = dict(request, purpose="RESTORE_EMPTY", operationId=str(uuid.uuid4()), snapshotSha256=snapshot_hash,
            databaseName="allocation_restore", ownerRole="restore_owner", maintenanceRole="restore_maintenance", runtimeRole="restore_game")
        restore_request["target"] = dict(target, databaseUuid=str(uuid.uuid4()), generation=str(uuid.uuid4()))
        restore_request["worldRoot"] = str(manager / "instances/persistent-01/generations" / restore_request["target"]["generation"] / "world")
        restore_world = Path(restore_request["worldRoot"])
        restore_world.mkdir(parents=True)
        make_private(restore_world, directory=True)
        target_shop = restore_world.parent / ("config/SushiEricServerMod/shop_data" if (args.restore_adopt or args.media_restore) else "shop_data")
        target_shop.mkdir(parents=True)
        make_private(target_shop, directory=True)
        restore_profiles = dict(admin=profiles["admin"], maintenance=profile("restore_maintenance", "allocation_restore", "restore"))
        restore_raw = canonical(restore_request)
        restore_metadata = {key: restore_request[key] for key in ("purpose", "operationId", "target", "snapshotSha256")}
        restore_metadata["requestSha256"] = digest(restore_raw)
        restore_capacity = dict(capacity, operation=restore_metadata)
        restore_cap_raw = canonical(restore_capacity)
        probe = dict(format=1, connectionReference="fixture", **restore_request["target"], worldRoot=str(restore_world),
            ownershipDirectory=request["ownershipDirectory"], operationId=restore_request["operationId"],
            requestSha256=digest(restore_raw), capacityConfirmationSha256=digest(restore_cap_raw), ownerRole="restore_owner",
            connection=restore_profiles["maintenance"]["connection"], secretRoot=str(vault), secretFile=restore_profiles["maintenance"]["secretFile"])
        probe_path = protect(settings / "restore-target-probe.json", canonical(probe))
        target_fixture = root / "target-fixture"
        target_fixture.mkdir()
        java_fixture("lookup", probe_path, target_shop, target_fixture)
        target_lookup = json.loads((target_fixture / "lookup.json").read_bytes())
        restore_settings = dict(format=1, target=target_lookup, failed=source_lookup,
            snapshotDirectory=str(media_fixture / "snapshot"), snapshotSha256=snapshot_hash,
            runtime=json.loads((media_fixture / "plan.json").read_bytes())["runtime"], failure=failure, ownerRole="restore_owner",
            capacity=dict(binding=target_lookup["binding"], operationId=restore_request["operationId"], requestSha256=digest(restore_raw),
                snapshotSha256=snapshot_hash, failureSha256=failure["sha256"], confirmationSha256=digest(restore_cap_raw)))
        restore_backend = PostgresqlBackend(artifact_id=backend.artifact_id, tools=tools, profiles=restore_profiles, java=args.java,
            classpath=classpath, host_files=host_files, settings_root=settings, data_roots=[manager, data, distribution],
            connection_reference="fixture", owner_role="restore_owner", runtime_role="restore_game", model_runtime=backend.model_runtime,
            restore_settings=restore_settings,
            session_source=args.bundle / "adapter/PostgresAllocationSession.java" if args.bundle else None)
        restore_control = PostgresqlAllocation(registry, restore_backend)
        if args.media_restore:
            if args.bundle is None: raise RuntimeError("S3受入には正式bundleが必要です")
            from dev_server.postgresql_media_restore_fixture import accept_media_restore
            accept_media_restore(args, registry, token, backend, source_lookup, restore_backend, restore_request,
                restore_raw, restore_cap_raw, approval, bootstrap, result_record, profile, protect, classpath)
            (root / "acceptance.json").write_bytes(canonical(result_record))
            return
        if args.restore_adopt:
            if args.bundle is None: raise RuntimeError("S5受入には正式bundleが必要です")
            from dev_server.postgresql_restore_fixture import accept_restore
            accept_restore(args, registry, token, restore_backend, restore_request, restore_raw,
                restore_cap_raw, approval, bootstrap, result_record, profile, protect, classpath)
            result_record["realSnapshotSha256"] = snapshot_hash
            (root / "acceptance.json").write_bytes(canonical(result_record))
            return
        else:
            with restore_control.allocate(token, restore_raw, restore_cap_raw, digest(restore_cap_raw),
                    capacity_approval=approval, deadline=time.monotonic() + 90) as restore_receipt:
                result_record["restoreEmpty"] = restore_receipt
                if bootstrap("SELECT to_regclass('public.flyway_schema_history') IS NULL AND to_regclass('public.database_identity') IS NULL;", "allocation_restore") != "t":
                    raise RuntimeError("RESTORE_EMPTYを初期化してしまいました")
                try: restore_backend.adopt({})
                except NotImplementedError: result_record["mediaAdoptRejected"] = True
                else: raise RuntimeError("媒体なしでadoptを受け付けました")
        if not args.restore_adopt:
            try:
                with restore_control.allocate(token, restore_raw, restore_cap_raw, digest(restore_cap_raw),
                        capacity_approval=approval, deadline=time.monotonic() + 30):
                    raise AssertionError("close後のRESTORE_EMPTYを再使用しました")
            except (ValueError, RuntimeError): result_record["closedRestoreRejected"] = True
        result_record["realSnapshotSha256"] = snapshot_hash
        print("実snapshotから公開RestoreHostの空割当・session close・再使用拒否: 成功", flush=True)
        failure_profile = profile("failure_maintenance", "allocation_failure", "failure")
        protect(Path(failure_profile["secretFile"]), b"different_fixture_password")
        protect(Path(failure_profile["passfile"]), ("127.0.0.1:%d:allocation_failure:failure_maintenance:different_fixture_password\n" % args.port).encode())
        failing_backend = PostgresqlBackend(artifact_id=backend.artifact_id, tools=tools,
            profiles=dict(admin=profiles["admin"], maintenance=failure_profile), java=args.java, classpath=classpath,
            host_files=host_files, settings_root=settings, data_roots=[manager, data, distribution], connection_reference="fixture",
            owner_role="failure_owner", runtime_role="failure_game", model_runtime=backend.model_runtime)
        failed_request = dict(request, operationId=str(uuid.uuid4()), databaseName="allocation_failure", ownerRole="failure_owner",
            maintenanceRole="failure_maintenance", runtimeRole="failure_game")
        failed_request["target"] = {name: str(uuid.uuid4()) for name in target}
        failed_request["worldRoot"] = str(manager / "instances/persistent-01/generations" / failed_request["target"]["generation"] / "world")
        failed_raw = canonical(failed_request)
        failed_metadata = {key: failed_request[key] for key in ("purpose", "operationId", "target", "snapshotSha256")}
        failed_metadata["requestSha256"] = digest(failed_raw)
        failed_cap = canonical(dict(capacity, operation=failed_metadata))
        try:
            with PostgresqlAllocation(registry, failing_backend).allocate(token, failed_raw, failed_cap, digest(failed_cap),
                    capacity_approval=approval, deadline=time.monotonic() + 30):
                raise AssertionError("認証失敗を成功扱いしました")
        except ValueError:
            pass
        if bootstrap("SELECT count(*) FROM pg_database WHERE datname='allocation_failure';") != "1":
            raise RuntimeError("失敗DBが保持されていません")
        with registry.transaction(read_only=True) as connection:
            state = connection.execute("SELECT status FROM runtime_operations WHERE id=?", (failed_request["operationId"],)).fetchone()[0]
            held = connection.execute("SELECT count(*) FROM reservations WHERE operation=?", (failed_request["operationId"],)).fetchone()[0]
        if state != "RECOVERY_REQUIRED" or held != 3: raise RuntimeError("失敗DBの予約/不明状態が保持されていません")
        result_record["authenticationFailureTargetRetained"] = True
        print("実認証失敗の非対話終端・失敗DB/元要求/予約保持: 成功", flush=True)
        (root / "acceptance.json").write_bytes(canonical(result_record))
        print("NEW_GAME公開CLI・初回identity/由来・CONNECT遮断・同target再使用拒否: 成功", flush=True)

    finally:
        if started or (data / "postmaster.pid").exists():
            command([binary / "pg_ctl.exe", "-D", data, "-m", "fast", "-w", "-t", "30", "stop"])
            if process_handle:
                if kernel.WaitForSingleObject(process_handle, 5000) != 0: raise RuntimeError("自己PGが終了していません")
                kernel.CloseHandle(process_handle)
            print("自己PGの正常停止・PID終了: 確認済み", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("root", "pg-archive", "pg-lock", "host-archive", "release-inputs", "java"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--prepared-tools", type=Path)
    parser.add_argument("--bundle", type=Path)
    parser.add_argument("--media-restore-normal", action="store_true", help="S3正常系だけを新規fixtureで再受入する")
    parser.add_argument("--media-restore", action="store_true", help="#54 S3の登録媒体復元fixtureを実行する")
    parser.add_argument("--snapshot-media", action="store_true", help="#54 S2の限定媒体fixtureを実行する")
    parser.add_argument("--restore-adopt", action="store_true", help="S5の限定全体復元fixtureも実行する")
    run(parser.parse_args())
