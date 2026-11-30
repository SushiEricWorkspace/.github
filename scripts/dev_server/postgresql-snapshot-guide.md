# PostgreSQL媒体の採取（#54 S2）

PG layout v2の正常停止点から、公開Snapshot APIのworld/shop/custom dumpと、管理側のportable追加fileを一組で保存します。復元・reset・candidate/template公開は後続スライスまで拒否します。#64のH認証生成・監督・汎用sessionは実装しません。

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
- evidence/: source-point.json、completed-point.json、stop-proof.json、save-request.json、save-response.json。元停止proofと原文hashを不変に束縛します。
- 外側manifest: 元operation/request・generation/artifact・layout・停止proof・Data manifest/plan・容量確認・tool閉包・実DB catalog・完了記録・追加file/evidence hashを束縛します。COMPLETEは外側manifestの元bytesのhashです。

layoutは実行世代の既存v2を記録します。そのexcludedPathsは従来どおりですが、PG媒体のworldはdata/ではなく公開Data専用のpostgresql/world/へ収録し、Data planを正本とします。既存layoutや固定Modの意味を変更せず、session.lockの扱いをlegacy collectorから流用しません。

## 容量と秘密

容量確認はformat 1のwrapper（postgresqlとmedia）を独立hashで承認します。postgresqlは既存PG容量形式でpurpose=SNAPSHOT、targetは採取元のdeployment/database/world/generation、snapshotSha256はnullです。requestSha256は元payloadのcanonical hashです。mediaは保存先path・実device/volume測定・fileBytes/archiveBytes/concurrentBytes/marginBytesを記録します。圧縮後dumpサイズから必要量を推測せず、DB/index由来の見積りを使います。同じvolumeではPGと媒体の必要量を合算し、plan入手後・dump直前・正常確定前にも再確認します。

port・生成名・secret配置・TLS・容量・期限は独立した運用入力で、fixture値を既定値へ流用しません。secret/passfileはroot外の既存保護slotを保持して照合し、子環境にだけ固定passfile参照を渡します。秘密本文をbundle/媒体/Registry/argv/logへ保存しません。

## 障害と検証範囲

helper/tool終了・応答喪失・期限/容量不足・差替え・copy/dump/検証/close/公開失敗では、原本・途中媒体・journal・全予約を保持しRECOVERY_REQUIREDとします。maintenanceやdirtyを自動正常化せず、DB/媒体削除・同target再試行もしません。完成媒体があってもRegistry未登録なら登録済みverifyとして成功させません。

単体テストは実FS/Registryと専用fakeで障害を注入します。Windows専用PGでは公開writerの正常点と実Snapshot helper/toolを使い、OS lock・DB fence/marker・transaction不在・実archiveとlive/dirty拒否を確認します。この公開writer fixtureを実Mod本人認証の再受入とは扱いません。macOS・別媒体復元・restore/adopt・実P/M接続の後続受入は、それぞれの結果で区別します。
