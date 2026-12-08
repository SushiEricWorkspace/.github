# PostgreSQL媒体の採取と復元（#54 S2/S3）

PG layout v2の正常停止点から、公開Snapshot APIのworld/shop/custom dumpと、管理側のportable追加fileを一組で保存します。復元は独立承認されたRESTORE_EMPTY専用入口を使います。PG候補化・templateの独立検証/昇格・reset/template-init・別保存先コピーも同じData媒体を使用します。#64のH認証生成・監督・汎用sessionは実装しません。

## 登録と入口

独立承認した固定bundle・libpq tool閉包・maintenance profileからPostgresqlBackendを作り、PostgresqlSnapshotBackendへ承認済みlookup settingsとcanonical bytesのSHA-256を渡します。binding/shopと割当由来3参照は既存PG世代の正本と一致させます。接続情報・秘密本文・任意argvをsnapshot要求へ渡す入口はありません。

    from dev_server.postgresql_snapshot_backend import PostgresqlSnapshotBackend

    snapshot_backend = PostgresqlSnapshotBackend(backend, maintenance_settings, settings_sha256)
    registry.snapshot.configure_postgresql(
        instance_id, snapshot_backend,
        capacity_raw=capacity_raw,
        capacity_sha256=capacity_sha256,
        capacity_approval=capacity_approval,
        timeout_seconds=timeout_seconds,
    )
    result = registry.execute("snapshot", payload, operation_id=operation_uuid)

登録はPの独立依存です。汎用CLIが設定を自動探索・生成する機能はありません。Pの通常PG起動依存も登録済みである必要があります。固定bundleにadapter/PostgresSnapshotSession.javaがなければ代替helperを探索せず拒否するため、収録して再freezeします。GAV・Mod pin・vectorは変更しません。

payloadは既存createのaction/snapshotIdとinstanceId/leaseId/epoch/expectedGenerationです。operationIdはcanonical UUIDとし、別要求・同じ失敗先・完了済みIDを再実行しません。verifyは登録済みsnapshotIdと独立backendを使い、元manifest hash・固定runtime/tool・公開Data検証を全て要求します。

dry-runは登録正本・停止proof・元正常点/保存原文・固定入力・容量/DB catalogを観測し、採取予約・settings file・maintenance fence・媒体を生成しません。Dataの正式admission・所有lock取得の成功は示さず、本実行で再検証します。

## 停止点と作用順序

1. 同じlease/epoch/run/generation/artifactの正常停止、M/childと全writer終了、保留操作不在を確認します。認証済みSAVE_REQUESTED/COMPLETIONの原文hashとDataの正常保存要求を一致させます。
2. 元割当のDB OID/owner/tablespace/cluster、game CONNECT閉鎖、操作に束縛したPG/媒体容量を確認します。短いRegistry transactionでinstance・cluster・generation・artifact・snapshotを予約します。
3. 元OIDを検査する既存CONNECT境界でmaintenance roleだけを接続可能にし、公開SnapshotHostの一操作sessionを開きます。maintenance本人のOS record lockとDB fenceを全copy/dump寿命で保持します。Pythonのflock等へ置き換えません。
4. 公開planのworld/shop全fileと空directoryを通常コピーします。world/session.lockを含め、本人のsushieric/db-access.lockだけを除外します。world内shopは別treeです。
5. schema/data/post-dataを含む固定pg_dump custom出力をstdoutから保存しながらhash化します。PG*上書き・URI/conninfo・別DB/role/passfile・任意optionを受け付けません。全archiveをpg_restoreのSQL出力modeで読み切り、出力は保存/表示せず破棄します。
6. 公開SnapshotSession.completeが元DB点・sequence・schema・元file集合とコピーを再照合します。返るdump hashを固定tool stdoutのhashと一致させます。正常記録はmaintenance_completeになり、元Mの正常保存証拠を引き継ぎます。
7. 正常記録と媒体を照合して本人sessionを正常closeし、maintenance CONNECTを閉じます。元row・全予約・DB・容量・期限・追加file・runtimeを再照合して媒体公開/登録を確定します。game CONNECTは解放せず、開始時の既存gateが担当します。

copy/dump中の長いDB transactionは使いません。公開Data APIが短い検証/fence操作を行い、copy期間はOS lockとmaintenanceで新規actorを止めます。単なるMVCC dumpだけで全worldの同時性を主張しません。

## 媒体形式

PG媒体はmanifest schemaVersion 2、root集合はdata/・postgresql/・evidence/・manifest.json・COMPLETEです。旧schemaVersion 1のdata/だけの媒体と混在させません。

- postgresql/: 公開Data媒体を変更せず収録。world/・shop_data/・database.dump・.snapshot-operation/plan.json・manifest.jsonです。Data manifestが正常停止点、DB identity/marker、schema/checksum、sequence、runtime/tool版、dump/file hashを結びます。DB全表の独自hashは作りません。
- data/: rootのserver.propertiesとaccount file、既存分類済みconfigの追加fileです。world/shopやpostgresql.json、secret/passfileを混ぜません。既存のport/RCON秘密/管理設定の除去を再利用します。
  固定Modの共通configはmining/moneyとweapon_scoreの既知数値slotを保存します。weapon_scoreのitem/stat名は固定DataModel 0.5.0の集合に限定し、有限の非負値だけを受理します。未知キー・文字列・YAML拡張は拒否し、設定値を既定値へ置換しません。
- evidence/: source-point.json、completed-point.json、stop-proof.json、save-request.json、save-response.json。元停止proofと原文hashを不変に束縛します。
- 外側manifest: 元operation/request・generation/artifact・layout・停止proof・Data manifest/plan・容量確認・tool閉包・実DB catalog・完了記録・追加file/evidence hashを束縛します。COMPLETEは外側manifestの元bytesのhashです。

layoutは実行世代の既存v2を記録します。そのexcludedPathsは従来どおりですが、PG媒体のworldはdata/ではなく公開Data専用のpostgresql/world/へ収録し、Data planを正本とします。既存layoutや固定Modの意味を変更せず、session.lockの扱いをlegacy collectorから流用しません。

## 容量と秘密

容量確認はformat 1のwrapper（postgresqlとmedia）を独立hashで承認します。postgresqlは既存PG容量形式でpurpose=SNAPSHOT、targetは採取元のdeployment/database/world/generation、snapshotSha256はnullです。requestSha256は元payloadのcanonical hashです。mediaは保存先path・実device/volume測定・fileBytes/archiveBytes/concurrentBytes/marginBytesを記録します。圧縮後dumpサイズから必要量を推測せず、DB/index由来の見積りを使います。同じvolumeではPGと媒体の必要量を合算し、plan入手後・dump直前・正常確定前にも再確認します。

SNAPSHOTは容量確認の用途であり、DB割当要求はNEW_GAME/RESTORE_EMPTYだけを作用前に受理します。

採取時はbackend.data_rootsの申告に加え、実registry.root・実generation・world/shopを秘密分離対象へ必ず追加します。既存の承認・分離検証で全profileのsecretRoot/secretFile/passfileと固定settings領域を検査し、予約・媒体作成前に拒否します。このroot集合は後のtool/秘密保持でも維持します。秘密らしいfilenameの個別除外は行いません。

port・生成名・secret配置・TLS・容量・期限は独立した運用入力で、fixture値を既定値へ流用しません。secret/passfileはroot外の既存保護slotを保持して照合し、子環境にだけ固定passfile参照を渡します。秘密本文をbundle/媒体/Registry/argv/logへ保存しません。

## 障害と検証範囲

helper/tool終了・応答喪失・期限/容量不足・差替え・copy/dump/検証/close/公開失敗では、原本・途中媒体・journal・全予約を保持しRECOVERY_REQUIREDとします。maintenanceやdirtyを自動正常化せず、DB/媒体削除・同target再試行もしません。完成媒体があってもRegistry未登録なら登録済みverifyとして成功させません。

単体テストは実FS/Registryと専用fakeで障害を注入します。Windows専用PGでは公開writerの正常点と実Snapshot helper/toolを使い、OS lock・DB fence/marker・transaction不在・実archiveとlive/dirty拒否を確認します。この公開writer fixtureを実Mod本人認証の再受入とは扱いません。macOS・別媒体リハーサル・実P/M接続の後続受入は、それぞれの結果で区別します。

## 登録媒体からの復元（S3）

Pは公開RestoreHost用のtarget/failed lookup、公開observeFailureの結果、未使用DB/role、新generation、capacity approvalを独立に用意します。 PG runtimeの独立承認を既に登録したP scopeでは別DB/世代へ上書きせず、全Mの正常停止・終了を確認した後、新しいRegistry/P承認scopeで次世代を準備します。復元入口でも重複を割当前に拒否します。元rootのlease/epoch・停止証拠・active・予約は新scopeでも再照合します。#148のRESTORE_EMPTY承認を再利用し、媒体CLIが接続先・秘密・DB名を自動生成しません。snapshot_backendは採取元の固定PostgresqlSnapshotBackendです。復元先の固定tool/runtimeも元媒体と同一である必要があります。

    registry.generation.configure_postgresql_restore(
        instance_id, restore_backend, game_profile,
        snapshot_backend=snapshot_backend,
        request_raw=allocation_request_raw,
        capacity_raw=capacity_raw,
        capacity_sha256=capacity_sha256,
        capacity_approval=capacity_approval,
        timeout_seconds=timeout_seconds,
    )
    result = registry.execute("restore", {
        **token, "snapshotId": snapshot_id,
        "artifactId": artifact_id, "generationId": new_generation,
        "acceptEula": True,
    }, operation_id=operation_id)

allocation_request_rawはpurpose=RESTORE_EMPTY、snapshotSha256は内側Data manifest hashです。operation_idはその割当UUIDと異なるIDを使います。外側manifestはRegistryの登録hashで検証し、内側pathは登録媒体のpostgresql/へ限定します。旧形式や別artifactへの変換、reset/templateはこの入口で行いません。空枠や通常停止枠ではLEASED_STOPPED・全writer/child/待受予約不在を要求します。既存PG世代が異常終了してRECOVERY_REQUIREDにある枠からのrestore/resetに限り、期限内同TOKEN・live M/H/child不在・全世代MのOS実終端（recorded_gone）・未完了操作が旧世代の失敗start/stop/mod-controlのみ・旧割当正本照合および旧DBのruntime/maintenance CONNECT閉門（dry-runは読取観測のみ）とpg_stat_activity残存backend・2PC 0件を割当前に確認して通過させます。既存activeがある場合、保持するfailed bindingとの完全一致を要求します。旧run_admissionのBLOCKED化、旧世代endpoint_reservations限定削除、旧失敗操作のSUPERSEDED化と一時予約削除は、親restore/resetの最終確定transaction内で原子的に行い、旧世代ディレクトリ・旧異常run記録・旧DB・永久DB予約は変更しません。

1. 元lease/epoch/run/generation/artifactと登録媒体を確認し、原本snapshot・artifact・元/新generationを親操作で保持します。
2. #148がcluster/DB/generationを予約し、template0の未初期化DB、閉じたgame CONNECT、限定owner/ACLを作って公開RestoreSessionを開きます。
3. 容量・配置を復元直前に再確認し、固定pg_restoreを保持したarchive fdから実行します。customの全schema/data/post-dataを単一transactionで復元し、filter・clean・create・任意optionは使いません。
4. Data planのworld/shop全fileと空directoryを新規targetへコピーし、集合・型・hashを照合します。元媒体・tool・profile・receiptの束縛も維持します。
5. ownerの下でPUBLIC権限を除き、maintenanceを限定権限へ整えて、同じ生存sessionの公開adoptを一度だけ呼びます。#142のDB/schema/ACL/sequence検証と#143 identity採用は公開adopt内部に委ね、内部SQLを複製しません。
6. 公開adoptの正常記録後にgameの通常DML権限を設定します。maintenanceのowner所属とCONNECTは閉じ、game CONNECTも閉じたままにします。最終receipt readback・容量・期限は既存のcluster予約中に確認します。
7. 採用済みreceiptを使って既存prepareがruntime・portable追加file・新しいinstance専用設定を構築し、元activeを前後照合して新世代へ切り替えます。元のseed・portable設定は保存し、port/RCON秘密/管理portを生成し直します。元世代/DBを削除しません。
8. 正常記録・実DB OID/CONNECT・容量・期限・Registryを照合後、親操作を確定します。game CONNECTは既存start gateだけが解放します。

I/O中はRegistry transactionを保持しません。Dataが同一worldの所有lockを正規directory順で取得・保持し、同一sessionの終了・失効後は復元先を再利用しません。途中restore・ACL/adopt/正常記録/世代構築/応答喪失では原本と失敗target・journal・保持参照を残しRECOVERY_REQUIREDにします。旧recoverのresume/rollbackでPG媒体targetや予約を解除しません。

Windows実PG受入ではCOMMITTED履歴・FK/trigger/Flyway・identity・sequenceを含む全体archiveを使います。元M認証とstart contextだけが限定fixtureであり、実Mod本人による採取/起動受入とは区別します。順序mutation・応答喪失・記録後失敗・容量不足は実Registry/専用fakeでも検証し、共有diskを枯渇させません。

## PG共有候補・template・reset（S4）

PGのcandidateは登録済み媒体から既存copy_verified_treeで一組をコピーします。Data内側のworld/shop/archive・保存証拠は変更せず、外側portable account一覧と設定だけを既存shared_dataで正規化し、新しいsnapshotId/hashへ登録します。schemaVersion=2の媒体形は維持し、候補の作成元・完成hashはsnapshot_operationsの不変要求/完成記録に結びます。私用PG媒体をそのまま共有templateとして受け付けません。

snapshot validate/promoteは既存の独立instance・固定fixture・明示承認の入口を再利用します。PGではS3の公開adopt receipt、元媒体hash、実Mod fixtureのcreate/verify結果、正常停止証拠を照合します。採用されたという事実だけでtemplateへ昇格しません。旧SQLiteテンプレートの自動promoteやPG変換は行いません。

resetのpayloadは通常の世代token・artifactId・generationId・acceptEula・templateIdです。template-initは従来のsourceRoot/templateHash/approvedBy/taskId/purposeも要求します。configure_postgresql_restoreの独立承認は新DB/新generationごとに用意し、既存の同一Restore session/adoptを使用します。source/targetのworld UUIDは固定Data APIの要件どおり同じworld来歴を保ち、DB UUIDとgenerationは新しくします。新world UUIDへ付け替えるAPIにはしません。

template-initのコピー元排他は既存template_guardを使用し、対応OS/architecture・Minecraft版・PG layoutを照合します。lease/epoch/run/generation/request・元template/媒体hashと元activeを前後確認し、失敗世代・元媒体・元DBは削除しません。

## 別保存先（S4）

configure_postgresqlの独立承認へbackup_directoryを加えます。親directoryは運用者が承認した新規private保存先とし、管理rootから分離します。payloadは通常tokenとaction=backup、snapshotId、backupIdだけです。保存先の自由pathは要求から受け取りません。

保存先に既存の同名directoryがあれば拒否し、既存copy_verified_treeで全file・hash・空directoryを耐久コピーします。媒体全体を公開Data verifierで再検証し、コピーのtreeHashと元/先manifest hashを操作記録へ束縛します。原本・途中物は自動削除しません。確定後の応答喪失は完成記録を格下げせず、同じoperationIdでの読戻しだけを許します。未完了コピーの再作用は拒否します。別物理ディスクであることの確認/承認は従来backup-guideの手順を守ります。同じdisk上のunit fixtureを別媒体実受入として報告しません。

復元はconfigure_postgresql_restoreのmedia_directoryへ承認済み保存先の媒体directoryを指定します。元snapshotの登録hashと一致する一組だけを受理し、内側Data manifest/snapshot hash・固定tool/profile・新DB/世代・容量確認は従来どおり照合します。秘密やPG data directoryをそのままコピーする機構にはしません。
