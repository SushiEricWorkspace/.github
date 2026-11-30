# 用途別PG割当（S3）

固定DataModel 0.4.0の公開APIへ接続する。GAV・既存Data/Mod API・Registry sqlite3のschemaは変更しない。既存のprepare/start/restore/reset/templateの公開入口をPGへ開放せず、S4/S5/#54の内部接続点を提供する。

## 受付と独立設定

`PostgresqlBackend.from_bundle(bundle, **settings)`はPG bundleを全検証し、同梱JDK・正式Host classpath・allocation session Java sourceを選ぶ。後続の各操作でも選択した全入力hashとtoolのnative集合を検査する。`tools`はdirectoryと全native実行file/libraryのhash mapで、隣接する未固定exe/DLL等は拒否する。任意CLI/SQL/追加optionを操作要求から受け取らない。

運用設定にはadmin/maintenanceの固定profile、owner_role/runtime_role、接続参照ID、settings_root、保護対象data_roots、必要なら承認済みrestore_settingsを渡す。profileはDataの許可された接続mapとroot外secret/passfileの参照だけ。role/DB/endpointは要求と完全一致させる。port/role名、秘密配置、TLS、容量/期限の運用既定値を作らない。

通常はfrom_bundleを使う。低水準constructorの実配布受入fixtureは、固定Mod正本から正式Host ZIP/JARのhashを検証して全展開byteを選ぶ。fixture単独の成功を実P/Mod bundleのprepare/start成功へ読み替えない。

`PostgresqlAllocation(registry, backend).allocate(token, request_raw, capacity_raw, capacity_sha256, capacity_approval=..., deadline=...)`はcontext manager。tokenはinstanceId/leaseId/epoch/expectedGenerationの既存貸出正本。deadlineは有限のmonotonic期限。Registry正本はLEASED_STOPPED・writer/child/未完了なしである必要がある。

request_rawはformat 1、purpose、operationId、target（deploymentUuid/databaseUuid/worldUuid/generation）、snapshotSha256、databaseName、ownerRole、maintenanceRole、runtimeRole、worldRoot、ownershipDirectory、artifactIdだけを持つ。NEW_GAMEのsnapshotSha256はnull、RESTORE_EMPTYは承認snapshot hash。元bytesのSHA-256を容量確認/公開Data設定/receiptへ同じ参照で渡す。

worldRootは当該instanceの新generation/worldに固定する。NEW_GAMEは未作成generationから始める。RESTORE_EMPTYは公開Dataのbinding承認に必要なworld/shop実体をcallerが先に準備する。既存内容の受付可否は公開RestoreHostが判断する。Python側へ空catalog検証を複製しない。world所有directoryをgeneration/snapshot内へ置かず、同worldで使う境界を維持する。

## 作用順序と権限

1. 独立profile/role/artifact、秘密領域、親PG*環境、容量確認を検査する。管理root・world・所有境界はcallerが保護対象リストを省略しても受付側で追加する。
2. 短いRegistry transactionで元lease/epoch/generation/run/artifactを採取し、既存runtime_operations/reservationsへ操作・cluster・DB・新generationを予約する。既存操作/target予約は再実行しない。
3. transaction外で元request/容量原文/予約を耐久記録する。容量を再確認し、PGが報告するdata_directory/system_identifier、実WALと既定DB volumeを照合する。
4. 未使用DB、role属性/所有role membership、gameの他DB接続遮断を確認。接続可能なtemplate DBも検査対象とする。限定CREATEDB allocatorは、承認ownerへSET ROLEでき、pg_defaultのCREATE権限を事前に持つ必要がある。ownerは限定NOLOGIN、maintenance/gameは非superuser・CREATEDB/CREATEROLE/replication/bypassrlsなし。gameは所有role/maintenance/強権roleへ切り替えられないことを確認する。
5. template0/pg_defaultへALLOW_CONNECTIONS=falseで作成。所有roleとしてPUBLICの全DB権限をrevokeし、maintenanceだけへCONNECTを付与してから接続を有効化する。public schema/default privilegeも閉じる。operational roleの作成や秘密生成を代行しない。
6. 下記の用途別公開Data処理を行う。DB名/OID/owner/tablespace/clusterと容量を前後照合する。
7. Data結果・容量参照・用途・元要求・新generation・元tokenをreceipt.jsonへ耐久記録。Registry正本を再照合してreceipt hashを同じ操作へ記録し、元bytesをreadbackしてから返す。active generation/Ready/start gateは変更しない。

DDLの根拠は[CREATE DATABASE](https://www.postgresql.org/docs/18/sql-createdatabase.html)、membership/SET ROLEは[role membership](https://www.postgresql.org/docs/18/role-membership.html)に従う。shared clusterの直列化/余裕確認は容量記録の運用承認とRegistry予約を使い、外部運用者の作業まで自動予約したとは扱わない。

## NEW_GAME

公開PostgresNewGameCliのprepareだけがFlywayと新DB identityを作る。返却receiptを保存後、ownerとして必要なobject権限をmaintenance/gameへ付与する。maintenanceからowner membershipを除き、runtime相当の最小権限へ縮小して同じ公開CLIのinitializeを実行する。ゲームroleのCONNECTは全工程で開けない。初期化actorのmaintenance CONNECTも完了後に閉じる。

初回world-id/origin/currentと公開PostgresRunStatusをreceiptへ結ぶ。SQL/COMMIT/初回記録/返却の不明時は再prepareや再initializeをしない。公開Data APIが拒否した未使用点を勝手に正常化しない。

## RESTORE_EMPTYとsession

restore_settingsは公開PostgresRestoreSettingsの固定値をそのまま使う。targetのbinding/接続/元要求/容量hash、source failure、snapshot hash、固定Data runtimeが一致する必要がある。snapshotがない設定はDB作成前に拒否する。

bundleへ固定したPostgresAllocationSession.javaは公開RestoreHost.approve/openと、限定媒体完了後の同一session.adoptを呼ぶ。返却Data receiptの原文参照を保持し、Pythonのallocate scope全体で同じJava本人のData session/OS所有lockを維持する。Flyway/migrate/baseline/repair、空検証SQLの複製、媒体copy/pg_restoreをこの入口へ追加しない。

receipt読取直後・DB/容量/記録I/O後の返却直前・scopeから戻った時点で同じprocessの終了を検査する。これはscope全体の生存証明ではない。S5/#54の作用は同一sessionへ接続して失効を監督する必要があり、poll成功だけで任意の外部媒体作用を許可しない。

正常scope終了時に同sessionをcloseし、DB生成識別/owner/cluster・CONNECT遮断・配置・容量・操作期限を再照合してからRegistryを完了する。未採用の場合RegistryはCLOSED_RETAINED、DB/新generation予約は保持する。同じtargetは新操作・同IDのいずれでも再使用しない。receiptのALLOCATED_EMPTYは観測した割当結果であり、現在もsessionがopenである証明やstart許可ではない。媒体なしのadoptは明示未対応で拒否する。S5/#54はこの寿命内へ媒体/検証/adoptを接続する必要がある。

## 証跡・失敗と検証範囲

manager/operations/pg-<operation UUID>へrequest.json、capacity.json、reservation.json、before.json、created.json、prepared.json（NEW_GAME）、data.json、receipt.jsonを段階ごとに新規作成する。原文は上書きしない。DB外I/OやIPC/SQLの間はRegistry transactionを保持しない。

予約後の例外・SQL失敗・容量低下・元lease/run変更・receipt読取不一致・返却後の例外はRECOVERY_REQUIREDとして、失敗DB・原本・全予約・pendingを保持する。DB/role/記録の自動削除や同名target再作成はしない。完了してもDB/新generationの予約を残し、S4/S5で照合して消費する。read-onlyのreceipt(operation_id)は再実行や起動許可ではなく、未確定操作は成功readbackにしない。

libpqは固定argv、--no-password、期限、子専用OS allowlist＋固定PG設定を使う。親PG*を継承して接続先を変えず、JVMへのJAVA_TOOL_OPTIONS等も継承しない。秘密本文はS2の保持readerで検査し、SQL/引数/log/Registry/bundleへ載せない。

accept-postgresql-allocation.pyは明示した新しい専用root/portと固定archive/正式Hostだけを使う受入scriptであり、共有PGを操作しない。24GiB/100GiBを小数確認し、正常停止と自己PID終了を確認して全DB/証跡を残す。snapshotは公開writerの実保存点から公開SnapshotHost・実pg_dumpで作る専用fixtureで、架空manifestを作らない。世界fileは専用fixtureであり、Minecraft本体の保存受入ではない。

単体fakeの失敗注入、Windowsの正式Host/実PG受入、実P/Mod・macOS native・#54の全schema/data/post-data復元/adoptを区別する。後者の未受入を単体成功で代替しない。旧C/W/Host入口、snapshot由来restore/reset/templateの公開実行拒否は維持する。

## S5の限定復元/adopt接続（Windows）

復元順序はsession-handoff-20261101/RESTORE-ORDER-CONTRACT.md（2026-11-30メイン確定）の追補を正本とする。旧DESIGN/SLICESの「検証→ACL→adopt」は、固定Data 0.4.0では次の順序へ置き換える。

復元直前容量/実配置再確認→固定archive全schema/data/post-data→callerの内容照合→owner/ACL設定→公開session.adopt(COMPLETE evidence)内のREAD ONLY検証/ACL再検査/新identity採用→正常記録→Registry/active→start CONNECT。

PostgresqlRestoreはPが独立に供給するrestore_media/verify_contents/set_permissionsを同一allocation scope中だけ順に実行する。callbackは実際の全終端後だけ証拠hashを返す。管理要求からSQL・tool・path/optionを受け取る入口ではない。媒体CLIを二重実装せず、#54はこの限定内部接続へ媒体を結ぶ。各作用前後で元Registry/receipt/DB/容量/期限/sessionを照合し、attempt/completeを排他記録する。adopt証拠は全3段階成功後にだけ作る。

PostgresAllocationSessionは同じ公開sessionでadopt一回とcloseだけを扱う。未完了証拠、応答不明、失効後、二重adoptは拒否し、元targetへ戻って再設定・再送しない。採用後のreceiptは元receipt.jsonを上書きせずadopted-receipt.jsonへ記録する。Dataの正常記録とclose/DB/容量の最終照合後だけRegistryのCOMPLETEDへ結ぶ。未採用closeは従来どおりCLOSED_RETAINED。

S4のprepareはINITIALIZED NEW_GAME又はADOPTED RESTORE_EMPTYの完了receiptだけを使う。採用されたworld/shop実体は維持し、正常記録と元bindingを照合して世代・activeを構築する。採用直後のGameSaved revision0も元採用記録と完全一致する場合だけ受け付ける。一般向けsnapshot restore/reset/templateの媒体未対応拒否は維持する。

accept-postgresql-allocation.py --restore-adopt --bundle BUNDLEは専用fixtureである。固定正式bundle/PG toolを使い、COMMITTED履歴/FK/trigger/Flyway/identity/sequence入り実archive、全体restore、限定内容照合、ACL、採用後Registry/start CONNECTと公開writer正常保存を検証する。startの認証文脈は合成fixtureで、実Registry/gate/PGを使う。実Modの新規受入を意味せず、S4のWindows実P/M証拠と区別する。応答喪失・記録後失敗のfakeと、専用PGの実tool/ACL失敗も区別する。macOS実機は未受入。

公開Dataの復元ACL再検査はownerと復元session roleだけを許す。採用前のset_permissionsはこの閉鎖ACLを設定し、採用成功後も同sessionを保持してconfigure_runtimeでgameの最小object権限を設定する。これは正式Hostのpostgresql-restore.md（採用後・close前のruntime role運用設定）に従う。どちらもCONNECTを開けず、採用後runtime権限失敗もtarget/正常記録/予約を保持して未確定とする。

媒体callbackはreceipt読取時のpollだけを寿命の証明にせず、実toolの全寿命で同じRestore processの失効を監督する。限定fixtureもpg_restore中を監督し、失効時は自分のclientだけを止め、copyの各file前にも確認する。#54は同じ監督を自身の媒体processへ接続する。未確認の作用を成功へ変換しない。
