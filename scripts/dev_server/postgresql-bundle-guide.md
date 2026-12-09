# PostgreSQL固定bundleと第1スライス

開発環境専用の.github#148を、1スライス=1 PRに分割する。各PRは`Refs #148`とし、全体の完成条件を単独では達成扱いにしない。優先度lowは既存障害の修正ではなく保存基盤の改善のため。

正本は#148の本文と2026-11-26案B差替えコメント、#147、M22/postgres-designのDESIGN.md §11〜14とDECISIONS.md、M23/github-64-redesignのCONTRACT-PLANB.mdとDECISION.md。旧C/W・pin recoverと旧64-PG-R→54-PG-S→64-PG-Fの依存順は差替え済み。

## 基準と再利用

- .github: feature/issue-64、後続pin更新の基準main `5676cfe211e82151db4d550e8a8113b766a12f7d`。fetch後の祖先関係を確認し、ff-onlyで更新した。developはない。
- Mod: `46501f7628d001afe6a052bf77b8e788a99f1a2e`（#646/#647）。正式入力正本のSHA-256は `1e0c4b3de0928c419baed0a378983b11f58e977cff505d6c77bc28bcbe15d560`。
- DataModel/Host: 0.5.0、`e519fa64e062302e44813175c261852b0aaae55a`。
- Core: 0.3.0、`9cbb7aaba545722d01fd5adae8d8eb2a50fa5f65`。

`release_inputs`の原本/タグ/POM/Host照合、Freezerとbundle hash、source lock、Registryの短いtransactionを再利用する。追加依存や自作migration/IPC/lock serviceは不要。Registry sqlite3を維持する。他ownerの#64 worktreeへ書き込まない。

## 分割計画

| スライス | 目的・変更範囲 | 完成条件 | 検証と依存 |
|---|---|---|---|
| S1 | 正式入力とPG bundle。contracts/runtime_bundle/release_inputs/database_adapter、PG検証とtest | 正式7成果物とhash/origin、clean Mod commitを固定。dataLayout v2の登録adapter 1件と外部rootなしを受付。runtime v3でstorage v2/PG layout/adapterを識別してfreeze/verify。新旧混入を拒否。PG起動/Host実行は後続まで拒否 | 固定Data/Host/Core/Modのみが前提。Python契約・release・bundle・adapter負例、実発行成果物の照合。実OSの起動・PG受入は含めない |
| S2 | PG非秘密参照/context/承認profile。contracts、Mod vector、generation/runtime/template、secret/passfile保護 | Data#142/#143のdeployment/database/world/generation参照とgenerationで変わらないworld所有境界をdescriptorへ結束。固定profileだけ許可しURI/conninfo/PG*環境/未知property・旧SQLite承認再使用を拒否。JNA/java.io.tmpdirとwire3を維持。snapshot由来restore/reset/templateは未対応拒否 | S1確定commit＋固定Data/Mod API/vector。Windows/macOS所有者/親dir/ACL・差替え・非対話認証失敗。#64へ固定runtime/contextを渡す。H起動/認証生成は実装しない |
| S3 | 容量確認と用途別割当。database_adapter、provision/capacity receipt、Registry前後照合 | PG data/WAL/DBの実volume記録をpurpose/operation/request/world/新generationへ結束。template0から未使用targetへ割当、CONNECT遮断・owner/ACL維持。NEW_GAMEのみFlyway初期化/新identity。RESTORE_EMPTYは未初期化検証とreceiptのみ。失敗DB/予約保持 | S2確定commit。専用fixture/fakeで不足/古い/欠落/別volume/共有cluster競合。実PGで用途取り違え/既存target/権限拒否。共有diskを枯渇させない |
| S4 | NEW_GAME prepare/start。generation_control/runtime_control/template_initialization、承認/descriptor | S3 receiptから新layout世代を構築し、Data#143のworld lock/fence/正常保存記録とMod#631のM gateへ接続。I/Oは短いRegistry tx外、元lease/epoch/run/generation/requestを前後照合。start gateでCONNECT解放。#54なしでNEW_GAME成立 | S3確定commit。Windows/macOSの実bundle・実P/M prepare/start/正常保存/再起動、live writer/dirty拒否。実P未受入をunitで代替しない。#64全体を前提にしない |
| S5 | RESTORE_EMPTY検証/adopt受入。限定fixture、receipt/guide | 実割当targetへ固定の全schema/data/post-data archiveを復元。#142検証→owner/ACL→#143新generation adopt→正常記録/Registry→start CONNECTの順序を確認。COMMITTED履歴/FK/trigger/Flyway/identity/sequenceを含む。DDL/data/post-data/ACL失敗は原本/targetを保持 | S3/S4確定commit。両OS・実PG受入。#54媒体CLIは二重実装せず、#54全体を前提にしない。#54は確定APIから媒体と全体実復元予行を完成。#64異常復旧受入だけがその媒体成果を待つ |

S1をprepare/startから分離する理由は、現freezeが旧C/W helperを収録し、現generationが旧LAYOUT_ID固定であるため。固定入力とDBへの実作用を同じPRに混在させず、受付と実行許可を分離する。DB参照自体はinstanceごとの値なのでbundleへ入れず、S2のgeneration/descriptorで公開DTOへ結ぶ。

## 完成条件9項目との対応

| Issue順 | 現状との照合 | 完成スライス・受入 |
|---|---|---|
| 1 | runtime_bundleはv2/旧layout、generation_controlはLAYOUT_ID固定 | S1 freeze/verify、S3/S4 NEW_GAME prepare/start。両OS・実P必須 |
| 2 | release_inputsの正式検証は再利用可能。旧profile/SQLite期待とC/W収録が残る | S1正式入力/Host、S2 profile/descriptor、S4実M |
| 3 | database_adapterはHost配布/CLI固定まで。PG用途別割当なし | S3実割当、S5全archive復元 |
| 4 | 旧generation/ReadyはPG検証→ACL→adopt順序ではない | S5順序mutation/実PG失敗保持、S4 start gate |
| 5 | connection_profilesはManager用でPG固定接続profileとは別責務 | S2注入/環境負例、S3別world非作用、S5restore対象固定 |
| 6 | local_ipc等の保護を再利用。PG slot/ACL実受入なし | S2両OS、S4実native/M、#64でH本人/固定閉包 |
| 7 | runtime_control._space/copy_spaceは管理rootのみ | S3容量fixture、S5復元直前再確認。実配置は運用入力 |
| 8 | Registryの短いtx/予約を再利用。PG結果不明receiptなし | S3/S4/S5 SQL/応答喪失/記録後失敗、元DB/target/予約保持 |
| 9 | template_initializationは旧layout一致のみ。PG媒体未対応 | S2/S4拒否、S3/S5確定API/vector/容量参照の引渡し |

## S1の不変契約

`runtime.json`のschemaVersion=3はruntime manifestの版であり、dataLayout schemaVersion=2とは別。layoutId=`sushieric-generation-postgresql-v1`、storageContractVersion=2、databaseAdapter=`postgresql-pgdump-v1`を必須とする。旧runtime v1/v2と旧layoutを上書きしない。

dataLayout v2の`databaseAdapters`は登録型`postgresql-pgdump-v1`だけを1件宣言し、`externalRoots`は空。実DBや秘密・URLを埋め込まない。generation/descriptorのDB参照はS2で固定Data APIへ接続する。PG snapshot manifestと媒体実行はまだ受付しない。

成果物hash/originの正本は固定Mod commitの`gradle/postgresql-release-inputs.json`。Git blob原本のSHA-256だけを管理側でpinし、`inputs/postgresql-release-inputs.json`へ収録する。Windows checkoutのCRLFだけを読取時にLFへ揃え、原本hashと照合する。同じhash一覧を管理側に複製しない。DataModel JAR/POM、同版Host ZIP/POM、Core JAR/POM/moduleの7件を固定し、既存発行lock/Release原本/タグ/POM照合を継続する。Hostのdocs/vector/licenseは実配布形式として収録し、全byteをbundleで検証する。旧C/W helperと旧managed候補はPGへ収録しない。

S1実装時点のfreeze/verifyは実JVM/PGを開始しない。PGのlaunch_commandとHost CLI選択は未対応として作用前拒否する。既存generation prepareとtemplate-initも旧layout限定なのでPGを拒否する。S1成功はNEW_GAME prepare/start、実P、両OSnative、実DB割当、実復元成功を意味しない。
PGのserver/gameTest classpathは固定DataModel/Coreの実解決JARを各1件参照する必要がある。runtimeのlaunchと保存server profileも照合し、正式JARの収録だけで実使用済みとは扱わない。管理起動用profileの承認はS2の担当範囲とする。
classpath・DLI classPathGroups・remapの参照先は、記録済み解決依存と固定したMod出力directoryに限定する。依存一覧外の追加JARは受け付けない。旧helperとmanaged候補の禁止パスはNFC/casefoldで判定し、旧C/W・proxyコマンド入口からのPG選択も拒否する。
directoryは`classes/<hash>`という保存名だけで許可しない。固定Mod commitのsource root配下にある`build/classes/{java,kotlin}/{main,gametest,postgresFixture}`と`build/resources/{main,gametest,postgresFixture}`だけを、`inputs/mod-outputs.json` version 1へ記録する。記録はsourceCommitとoutputs（source相対path・bundle directory・全fileの相対path/size/SHA-256）を持ち、verifyは内容hashで導いたdirectory名とbundle実体を照合する。空出力も固定markerで検証する。通常serverはmainのみ、gameTestは3 source setを参照できる。
出力記録のない旧S1 PG bundleは新しいverifyで受け付けない。既存bundleを変更・削除せず、検証済み入力から再freezeする。旧SQLite layout/runtimeの契約と保存データ形式は変更しない。
PGの段階prepare→freezeは正式監査入力でprepareし、その準備IDをfreezeへ渡す。S2以降は任意で固定Modのv2候補を指定でき、旧v1候補は渡さない。旧runtime v1/v2では従来どおり候補が必要。具体的な引数は[runtime出力ガイド](runtime-export-guide.md#正式ライブラリを使う場合)、S2の受付と未検証境界は[PG参照ガイド](postgresql-context-guide.md)を参照する。
正式監査入力/source lock v2の`publications`は固定Mod exporterの契約どおり6件を維持する。PGでは追加の`postgresqlCoreModule`にCore moduleの1件を指定する。欄はpublicationsと同じcoordinate/path/sha256/extension/classifier/originで、extensionはmodule、classifierは空文字。管理側でUUID別Mavenへコピーし、準備snapshotとbundleへ収録する。可搬lockではpathをfileへ変換する。Modへ渡すrecipeのpublicationsを7件へ変更しない。

## 後続へ渡す確定物と残る設定

- S1確定commit: runtime v3/dataLayout v2/adapter型、正式7成果物、Mod固定入力、旧helper非収録。#54/#64が消費する基盤。
- S2: 非秘密DB参照/world所有境界/profile/context/vector。#64が単一H限定入口・認証生成/監督を担当。
- S3: NEW_GAME/RESTORE_EMPTY API・用途固定receipt・容量参照/再確認・接続/owner/ACL境界。
- S4/S5: maintenance/fence・正常保存記録・検証/adopt・Registry/start条件。#54が媒体と全体実復元、#64がH実結合と媒体後の異常復旧を担当する。

S1にユーザー判断が必要な未確定仕様はない。後続のloopback/port、deployment、生成DB/role、root外secret/passfile、TLS、PG data/WAL配置と容量見積/有効期限は運用時に確定し、推測で埋めない。Data API不足が判明した場合はメインへ返し、共有契約を独断で変更しない。

Python test前RAM 8GiB、Gradle/Java helper前16GiB、PG起動前24GiB、全てC 100GiB以上を小数比較する。PG容量負例は専用fixture/fake。禁止ポート・保持資源・共有PG service・他worktree/プロセスへ作用しない。


## S4作業中のWindows freezeとの差分

固定JNA DLL・出典記録・独立観測helper sourceをbundleの必須fileへ加える。freeze/verifyは独立native観測や実PG/Mを開始しない。詳細と起動Profileは[PG参照ガイド](postgresql-context-guide.md#s4作業中のwindows固定native)を参照する。旧PG bundleを変更せず、現sourceと必要な正式入力から再freezeする。

両profileのclasspath・DLI・remapは実在する同じ凍結入力を参照する。新Modは正規buildで宣言済みのNO-SOURCE出力も用意する。管理側で非実在directoryを補完する処理は追加しない。

GameTest PG設定は元runDirectory直下だけを実行時slotへ分類し、実DB参照や秘密の内容を収録しない。独立native閉包はbundle外の承認itemにartifact/manifest hashと共に保持し、Pの承認入口で照合する。閉包未承認でのM起動と、限定PG準備を経ない汎用GameTest launchは拒否する。Windhawk除外済みの連絡後に独立閉包・Windows実P/Mを受け入れる。Darwin arm64の独立承認と実受入は[PG参照ガイド](postgresql-context-guide.md#darwin-arm64の独立native承認)を参照する。


### Loom生成runtime resource・DLI/remap（追補v2）

PG recipeのgeneratedResourcesはloom-mappingsとloom-minecraftだけを受理する。生成file・generator・全originをcompile前dependencyInputsへ結び、generatorは固定fabric-loom plugin、artifact originはrecipe.artifacts同一coordinate/path/hashを要求する。loom-minecraftは実使用したMojang download（client/serverのID、SHA-256、version metadataのsha1）とintermediary artifactへ結び、remapInputsからの参照を必須とする。mapping/Minecraft生成を管理側で再実装しない。

各profileのlaunchConfig.classPathGroupsは実DLIと文字列・group順序まで一致させ、全entryが同profile classpathに存在することを要求する。directoryは固定Mod出力の役割境界（server=main、gameTest=main/gametest/postgresFixture）を維持する。originalSha256とremovedEntriesはproducerの除去記録であり、管理側でfilterしない。gameTestで除去があっても件数だけでは拒否しない。

remapInputsはsource=artifactまたはgeneratedの宣言を、実remap fileと順序/path/hashで照合する。file自体と全entryのcompile前lockを必須とし、宣言外fileやlockだけに載るfileを許可しない。

inputs/generated-resources.json version 2へresources、mojangDownloads、profile別launchConfig/remap監査を収録する。source pathを可搬file参照へ変換し、除去entryはpathのSHA-256だけを記録する。originalSha256は元DLIのproducer出典記録として保持する。verifyは固定Loom/Minecraft、依存一覧、downloadのSHA-256/sha1、実DLI/remapをオフラインで再照合する。旧作業中PG bundleを編集せず、現sourceと新producer recipeから再freezeする。新Mod commit到着前は合成recipe検証だけとする。

同GAVのremap元artifactと実行用artifactを両方監査する場合、tool記録は実server classpathの実体へ結ぶ。実行用候補が複数残る場合は拒否する。


追補v2.2ではloom-minecraftのintermediary元artifactにentry=mappings/mappings.tinyとentrySha256を持たせ、loom-intermediary-tiny originの実fileへ結ぶ。両pathのcompile前lock・artifacts同一性・entrySha256とtiny SHA-256の一致、JAR内entryとtinyのbytes完全一致をfreeze/verifyで要求する。entry欠落・加工済みの不一致を推測で救済しない。実DLIのgroupが空の場合も空の宣言と完全一致し、profile/役割境界を変えず受理する。

## 正式0.5.0 / Core 0.3.0への更新

正式7成果物のhash/originは固定Modの正本だけを参照し、Core 0.2.0を
DataModel 0.5.0依存として扱わない。発行lockはpublicationExecuted、
workingTreeClean、remoteVerification.allHashesMatch=trueとtagCommitの一致を要求する。
Core moduleはMod用6件と分離したpostgresqlCoreModuleに保持する。

Host ZIPのdocs/vector/licenseは0.5.0の正式配布をそのままfreeze/verifyする。
Pのmod-control-vectors-v3-pg.jsonは#644の原本とbytes一致
（LF SHA-256: 586c97feac6ea9fb84b46b7ac9f5cdba85c24afa70f26e0bacfb05702d90db3e）。
合成wire相関vectorの一致をDarwin nativeやC4実受入の成功へ読み替えない。

Darwinの永続identityはVolume UUID＋符号なし64bit FILEIDになり、
旧0.4.0のdeviceによるidentityとは非互換。旧run・world・settings・容量/承認証拠・
snapshot・bundle・buildを保持し、新しいfixture/settings/承認証拠を生成する。
既存deviceの書換え、自動移行、元保存の再送、期限延長や強制解除は行わない。
配置/settings/容量、TOKEN/世代/binding/本文hash、HのOS world lock、PG fenceと
COMPLETE相関の検査を維持する。#54媒体moduleの変更は含めない。
Mac転送・通常OS再起動・実画面を伴うC4再受入は別承認の工程とする。
