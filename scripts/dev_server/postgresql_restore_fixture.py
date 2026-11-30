"""S5専用の全体archive/実PG受入。#54の汎用媒体CLIではない。"""
from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import subprocess
import time
import tempfile
import uuid
from .build_inputs import canonical, digest
from .postgresql_restore import PostgresqlRestore
from .postgresql_backend import PostgresqlBackend, child_environment
from .postgresql_capacity import measure_volume
from .fixtures import contract_documents
from .registry import initialize, Registry
from .local_ipc import make_private



def _guarded_restore_tool(backend, request, argv, deadline, stdout, stderr):
    """媒体toolの全寿命でRestore本人の失効を監督する。自己tool以外は停止しない。"""
    backend.check_session(request)
    process = subprocess.Popen(argv,stdin=subprocess.DEVNULL,stdout=stdout,stderr=stderr,
        env=backend._environment(backend.profiles["maintenance"]),creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    try:
        while process.poll() is None:
            backend.check_session(request)
            if time.monotonic() >= deadline:raise TimeoutError("復元tool期限を超過しました")
            time.sleep(.05)
        backend.check_session(request)
        return process.wait()
    finally:
        if process.poll() is None:
            process.terminate()
            try:process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def accept_restore(args, registry, token, backend, request, raw, cap, approval, sql, result, profile, protect, classpath):
    deadline = time.monotonic()+300
    media = Path(backend.restore_settings["snapshotDirectory"])
    manifest_raw = (media/"manifest.json").read_bytes()
    manifest = json.loads(manifest_raw)
    archive = media/"database.dump"
    original_db = sql("SELECT row_to_json(x) FROM (SELECT * FROM database_identity) x;","allocation_new")
    original_history = sql("SELECT row_to_json(x) FROM (SELECT count(*) AS count,max(transaction_id) AS last FROM transactions WHERE state='COMMITTED') x;","allocation_new")
    def archive_check():
        assert digest((media/"manifest.json").read_bytes()) == request["snapshotSha256"]
        assert digest(archive.read_bytes()) == manifest["dumpSha256"]
    def run_restore_tool(b, req, limit):
        archive_check()
        b._verify_files()
        tool=Path(b.tools["directory"])/("pg_restore.exe" if os.name == "nt" else "pg_restore")
        assert tool.name in b.tools["files"]
        conn=b.profiles["maintenance"]["connection"]
        argv=[str(tool),"--no-password","--no-owner","--no-privileges","--no-tablespaces","--exit-on-error",
              "--single-transaction","--host="+conn["host"],"--port="+conn["port"],
              "--username="+conn["role"],"--dbname="+conn["database"],"--role="+req["ownerRole"],str(archive)]
        with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as diagnostic:
            code=_guarded_restore_tool(b,req,argv,min(limit,time.monotonic()+90),output,diagnostic)
            diagnostic.seek(0)
            error=diagnostic.read(1048576).decode(errors="replace")
        # 診断本文や接続秘密は出力しない。失敗段階のSQL種別だけを記録する。
        flags=dict(copy="COPY " in error,alter="ALTER TABLE" in error,create="CREATE TABLE" in error)
        if code:raise RestoreToolFailure(flags)
        archive_check()
        return digest(canonical(dict(argv=argv,exitCode=0,archiveSha256=manifest["dumpSha256"])))
    def callbacks(b, req, mode=None):
        def restore(receipt, limit):
            if mode=="ddl":sql("CREATE TABLE public.players(id int);",req["databaseName"])
            if mode in ("data","postdata"):
                privilege="INSERT" if mode=="data" else "REFERENCES"
                sql("SET ROLE restore_owner; ALTER DEFAULT PRIVILEGES REVOKE "+privilege+" ON TABLES FROM restore_owner;",req["databaseName"])
            proof=run_restore_tool(b,req,limit)
            world=Path(req["worldRoot"]);shop=Path(b.restore_settings["target"]["shop"]["root"])
            for source,dest,entries in ((media/"world",world,manifest["plan"]["worldFiles"]),
                                        (media/"shop_data",shop,manifest["plan"]["shopFiles"])):
                for name,item in entries.items():
                    b.check_session(req)
                    file=dest/name
                    assert file.resolve().is_relative_to(dest.resolve())
                    if item["type"]=="directory":file.mkdir(parents=True,exist_ok=True)
                    else:
                        file.parent.mkdir(parents=True,exist_ok=True)
                        assert digest((source/name).read_bytes())==item["sha256"]
                        if file.exists():raise RuntimeError("既存target fileを上書きしません")
                        shutil.copyfile(source/name,file)
            return proof
        def contents(receipt,limit):
            archive_check()
            actual=sql("SELECT count(*)||':'||max(transaction_id) FROM transactions WHERE state='COMMITTED';",req["databaseName"])
            assert actual=="1:1"
            assert sql("SELECT last_value||':'||is_called FROM transactions_transaction_id_seq;",req["databaseName"])=="42:true"
            assert sql("SELECT count(*) FROM transaction_players WHERE transaction_id=1;",req["databaseName"])=="1"
            return digest(canonical(dict(committed=actual,sequence="42:true",archiveSha256=manifest["dumpSha256"])))
        def permissions(receipt,limit, *, runtime=False):
            if mode=="acl" and not runtime:b._sql("admin","REVOKE restore_owner FROM restore_maintenance;",deadline=limit)
            owner=req["ownerRole"]
            script='SET ROLE "'+owner+'"; REVOKE ALL ON ALL TABLES IN SCHEMA public FROM PUBLIC; REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM PUBLIC; REVOKE ALL ON ALL FUNCTIONS IN SCHEMA public FROM PUBLIC;'
            for role in ((req["runtimeRole"],) if runtime else (req["maintenanceRole"],)):
                script+=' GRANT USAGE ON SCHEMA public TO "'+role+'"; GRANT SELECT ON ALL TABLES IN SCHEMA public TO "'+role+'"; GRANT UPDATE ON database_identity TO "'+role+'";'
                script+=' GRANT SELECT,INSERT,UPDATE ON money_accounts,transactions,shop_stocks TO "'+role+'"; GRANT INSERT ON players,transaction_players,money_entries,shop_products,shop_trades,stock_changes,trade_deliveries TO "'+role+'";'
                script+=' GRANT INSERT,DELETE ON account_reservations,stock_reservations TO "'+role+'"; GRANT INSERT,UPDATE,DELETE ON placed_blocks TO "'+role+'"; GRANT USAGE,SELECT ON ALL SEQUENCES IN SCHEMA public TO "'+role+'";'
            b._sql("maintenance",script,deadline=limit)
            return digest(script.encode())
        return dict(restore_media=restore,verify_contents=contents,set_permissions=permissions,
                    configure_runtime=lambda receipt,limit:permissions(receipt,limit,runtime=True))
    final=PostgresqlRestore(registry,backend,**callbacks(backend,request)).restore(token,raw,cap,digest(cap),
        capacity_approval=approval,deadline=deadline)
    assert final["state"]=="ADOPTED" and final["data"]["status"]["state"]["stateRevision"]==0
    result["adopted"]=final
    from .postgresql_context import ContractError
    try:
        PostgresqlRestore(registry,backend,**callbacks(backend,request)).restore(token,raw,cap,digest(cap),
            capacity_approval=approval,deadline=time.monotonic()+30)
    except ContractError as error:
        assert "記録済み" in str(error), "別の失敗を同target再実行拒否に代用しません"
        result["closedRestoreRejected"]=True
    else:raise RuntimeError("採用済みtargetを再使用しました")
    assert sql("SELECT NOT has_database_privilege('restore_game','allocation_restore','CONNECT');")=="t"
    # 生成済みworld/shop実体は上書きせず、S4の正式世代構築へ渡す。
    artifact=registry.root/"artifacts"/backend.artifact_id
    shutil.copytree(args.bundle,artifact)
    game=profile("restore_game",request["databaseName"],"restore_game")
    registry.runtime.configure_postgresql("persistent-01",backend,game,capacity_approval=approval,prepare_timeout_seconds=600)
    prepared=registry.execute("prepare",dict(token,artifactId=backend.artifact_id,generationId=request["target"]["generation"],
        seed=148,acceptEula=True,allocationOperationId=request["operationId"]),operation_id="s5-adopt-prepare")
    result["restoredPrepared"]=prepared
    generation=Path(request["worldRoot"]).parent
    pg=registry.runtime.postgresql["persistent-01"]
    # 認証contextは限定合成fixture。起動gate・Registry正本・SQLは製品実装を使う。
    from .test_postgresql_context import vectors
    from .mod_control_startup import _Startup
    context={k:deepcopy(v) for k,v in vectors()["contexts"]["Windows" if os.name == "nt" else "Darwin"].items()
             if k in {"descriptorJson","owner","management","expectedEvidence"}}
    lookup=json.loads((generation/"postgresql.json").read_bytes())
    descriptor=json.loads(context["descriptorJson"])
    run="run-s5-gate-"+uuid.uuid4().hex;op="s5-gate-start"
    start_token=dict(token,expectedGeneration=request["target"]["generation"])
    descriptor.update(managementRoot=str(registry.root),instanceId=token["instanceId"],leaseId=token["leaseId"],epoch=token["epoch"],
        generationId=request["target"]["generation"],runtimeRunId=run,startNonce="s5-gate-nonce",artifactId=backend.artifact_id,
        runtimeManifestHash=digest((generation/"runtime/runtime.json").read_bytes()),worldRoot=request["worldRoot"],
        shopDirectory=lookup["shop"]["root"],database=lookup["binding"],postgresSettingsSha256=digest(canonical(lookup)))
    if os.name != "nt":
        descriptor["endpoint"] = dict(transport="macos-unix",
            address=str(registry.root/"manager/control"/run/"mod-control.sock"))
    context["descriptorJson"]=canonical(descriptor).decode()
    context["management"].update(leaseId=descriptor["leaseId"],epoch=descriptor["epoch"],
        generation=descriptor["generationId"],controller=descriptor["controller"])
    if os.name == "nt":
        from .postgresql_native import SHA256
        context["expectedEvidence"]["nativeSources"][0]["identity"]["sha256"]=SHA256
    fingerprint=digest(canonical(dict(command="start",payload=start_token)))
    with registry.transaction() as c:
        c.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",(op,fingerprint,"start",token["instanceId"],"PENDING","{}"))
        record=dict(nonce=descriptor["startNonce"],startOperationId=op,startRequestHash=fingerprint,manifestHash=descriptor["runtimeManifestHash"])
        c.execute("INSERT INTO runs VALUES(?,?,?,?)",(run,token["instanceId"],request["target"]["generation"],canonical(record).decode()))
        c.execute("UPDATE instances SET state='STARTING',pending=1,run_id=? WHERE id=?",(run,token["instanceId"]))
        c.execute("INSERT INTO run_admission VALUES(?,?,?,?,?,?,?,?,?,?)",(run,token["instanceId"],token["leaseId"],token["epoch"],
            request["target"]["generation"],descriptor["startNonce"],"CLOSED",0,digest(canonical(descriptor)),op))
        c.execute("INSERT INTO reservations VALUES(?,?,?,?,?)",(op,"artifact:"+backend.artifact_id,token["instanceId"],token["leaseId"],token["epoch"]))
    leaf=registry.root/"manager/control"/run;leaf.mkdir(parents=True)
    startup=object.__new__(_Startup);startup.registry=registry;startup.version=3
    pg.grant(start_token,context,time.monotonic()+120,verify=lambda c:startup._row(c,start_token,context,0)[3])
    assert sql("SELECT has_database_privilege('restore_game','allocation_restore','CONNECT');")=="t"
    result["restoredStartConnect"]=True
    source=Path(__file__).with_name("PostgresRestoreWriterFixture.java")
    writer=subprocess.run([str(backend.java),"-cp",__import__("os").pathsep.join(map(str,classpath)),"--source","21",str(source),
        str(generation/"postgresql.json")],capture_output=True,env=child_environment(backend.java.parent),timeout=60,creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    assert writer.returncode==0,"採用後の公開writer開始/正常保存が失敗しました"
    saved=json.loads(writer.stdout);assert saved["binding"]==lookup["binding"] and saved["phase"]["type"]=="game_saved"
    with registry.transaction() as c:
        c.execute("UPDATE instances SET state='STOPPING' WHERE id=?",(token["instanceId"],))
        c.execute("UPDATE run_admission SET gate='BLOCKED',revision=revision+1 WHERE run=?",(run,))
        row=dict(registry._instance(c,token["instanceId"]))
    pg.revoke(row,generation,time.monotonic()+60)
    pg.finish_stop(row,generation,time.monotonic()+60,saved["phase"]["evidence"]["request"])
    result["restoredNormalSave"]=saved
    with registry.transaction() as c:
        c.execute("UPDATE instances SET state='LEASED_STOPPED',pending=0 WHERE id=?",(token["instanceId"],))
        c.execute("UPDATE runtime_operations SET status='COMPLETED',response=? WHERE id=?",
            (canonical(dict(fixture=True,connectOpenedThenClosed=True)).decode(),op))
        c.execute("DELETE FROM reservations WHERE operation=?",(op,))
    result["gateFixtureOnly"]=True
    # 以下は独立Registry/未使用targetで失敗予約を保持する実PG負例。
    negatives={}
    original_passfile = Path(backend.profiles["maintenance"]["passfile"]).read_bytes()
    for mode in ("ddl","data","postdata","acl","adopt_acl"):
        inv=deepcopy(registry.inventory);m=args.root/("negative-"+mode);inv["managementRoot"]=str(m);inv["backup"]["destination"]=str(m.parent/("backup-"+mode))
        initialize(inv,operation_id="s5-init-"+mode.replace("_","-"));reg=Registry(m)
        lease=reg.execute("acquire",dict(instanceId="persistent-01",owner="s5-fixture",ttlSeconds=3600),operation_id="acquire-"+mode.replace("_","-"))
        tok=dict(instanceId="persistent-01",leaseId=lease["leaseId"],epoch=lease["epoch"],expectedGeneration=None)
        req=deepcopy(request);req.update(operationId=str(uuid.uuid4()),databaseName="restore_"+mode)
        req["target"].update(databaseUuid=str(uuid.uuid4()),generation=str(uuid.uuid4()))
        req["worldRoot"]=str(m/"instances/persistent-01/generations"/req["target"]["generation"]/"world")
        world=Path(req["worldRoot"]);world.mkdir(parents=True);make_private(world,directory=True)
        shop=world.parent/"config/SushiEricServerMod/shop_data";shop.mkdir(parents=True);make_private(shop,directory=True)
        pr=profile("restore_maintenance",req["databaseName"],"restore")
        pr["passfile"]=str(protect(args.root/"vault"/(mode+".pass"),Path(pr["passfile"]).read_bytes()))
        raw2=canonical(req);meta={k:req[k] for k in ("purpose","operationId","target","snapshotSha256")};meta["requestSha256"]=digest(raw2)
        capacity=json.loads(cap);capacity["operation"]=meta;cap2=canonical(capacity)
        probe=dict(format=1,connectionReference="fixture",**req["target"],worldRoot=req["worldRoot"],ownershipDirectory=req["ownershipDirectory"],
            operationId=req["operationId"],requestSha256=digest(raw2),capacityConfirmationSha256=digest(cap2),ownerRole=req["ownerRole"],
            connection=pr["connection"],secretRoot=pr["secretRoot"],secretFile=pr["secretFile"])
        target=backend.runtime_host("lookup",probe,shop=shop,deadline=time.monotonic()+60)
        settings=deepcopy(backend.restore_settings);settings.update(target=target)
        settings["capacity"].update(binding=target["binding"],operationId=req["operationId"],requestSha256=digest(raw2),confirmationSha256=digest(cap2))
        b=PostgresqlBackend.from_bundle(args.bundle,tools=backend.tools,profiles=dict(admin=backend.profiles["admin"],maintenance=pr),
            settings_root=backend.settings_root,data_roots=[m,args.root/"data"],connection_reference="fixture",owner_role=req["ownerRole"],
            runtime_role=req["runtimeRole"],restore_settings=settings)
        b._sql("admin","GRANT restore_owner TO restore_maintenance WITH INHERIT FALSE,SET TRUE;",deadline=time.monotonic()+30)
        if mode=="adopt_acl":
            real=b.adopt
            def changed(evidence,*,deadline):
                sql("GRANT SELECT ON money_accounts TO PUBLIC;",req["databaseName"])
                return real(evidence,deadline=deadline)
            b.adopt=changed
        try:
            PostgresqlRestore(reg,b,**callbacks(b,req,mode)).restore(tok,raw2,cap2,digest(cap2),capacity_approval=approval,deadline=time.monotonic()+180)
        except (ValueError,RuntimeError,RestoreToolFailure) as error:
            if mode in ("ddl","data","postdata"):
                assert isinstance(error,RestoreToolFailure), "tool段階以外の失敗を代用しません"
                assert error.phase[{"ddl":"create","data":"copy","postdata":"alter"}[mode]], "失敗したSQL段階が異なります"
            elif mode=="acl":
                assert not b._adopt_attempted, "ACL完了前にadoptを試みました"
            else:
                assert b._adopt_attempted and "RESTORE_ACL" in str(error), "別のadopt失敗をACL再検査に代用しません"
            with reg.transaction(read_only=True) as c:
                oprec=c.execute("SELECT status FROM runtime_operations WHERE id=?",(req["operationId"],)).fetchone()
                refs=c.execute("SELECT count(*) FROM reservations WHERE operation=?",(req["operationId"],)).fetchone()[0]
            assert oprec[0]=="RECOVERY_REQUIRED" and refs==3
            assert sql("SELECT NOT has_database_privilege('restore_game','"+req["databaseName"]+"','CONNECT');")=="t"
            negatives[mode]=dict(retained=True,reservations=refs,error=type(error).__name__,phase=getattr(error,"phase",None))
        else:raise RuntimeError("専用PG負例を成功扱いしました: "+mode)
        assert sql("SELECT row_to_json(x) FROM (SELECT * FROM database_identity) x;","allocation_new")==original_db
        assert sql("SELECT row_to_json(x) FROM (SELECT count(*) AS count,max(transaction_id) AS last FROM transactions WHERE state='COMMITTED') x;","allocation_new")==original_history
        archive_check()
    protect(Path(backend.profiles["maintenance"]["passfile"]), original_passfile)
    result["restoreNegatives"]=negatives
    print("S5全体復元/adopt・Registry/実CONNECT gate・公開writer正常保存・実PG失敗保持: 成功",flush=True)


class RestoreToolFailure(RuntimeError):
    def __init__(self,phase):
        super().__init__("固定全体pg_restoreの失敗")
        self.phase=phase
