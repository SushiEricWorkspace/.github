# 固定開発runtimeの出力

登録済みのタスクworktreeをビルドし、ソースworktreeの寿命とMinecraftの実行環境を分離するときに使います。
配置・担当の管理は[worktreeガイド](worktrees-guide.md)、データ契約は[README](README.md)を参照してください。
Python 3.12、JDK 21と、同じtaskに登録したSushiEricDataModel・Mod・`.github`が必要です。
開発版経路ではSushiEricCombatCoreのソース登録も必須です。変更対象以外のrepoは確定した完全commit hashで依存登録します。
正式版経路（`--release-input-lock`）ではCoreソースの登録は不要で、監査済みCore成果物を入力にします。
`build-dev-runtime.py`は登録済みtaskの`.github/scripts`から実行してください。primaryや別taskのhelperコピーは、ビルド生成物を作る前に拒否します。

## ビルド

```bash
python3.12 -B scripts/build-dev-runtime.py --task-root /workspace/worktrees/issue-123-a --owner codex-session-a --store /workspace/minecraft-dev/artifacts
```

`--store`には運用者が初期設定したartifact領域を指定します。未設定の管理rootや他人のrunをコピー・初期化しません。
同一taskのGradle実行はOS lockで直列化し、登録ownerの引継ぎとworktree削除もビルド中は拒否します。
開発版経路ではSushiEricDataModelとCombatCoreをtask専用Mavenへ発行し、取得した完全座標でModをビルドします。
SushiEricDataModel・CombatCore・Mod・`.github`を同じownerのtaskへ登録してください。
新規taskではIssueが属する単一の変更repoを`--repos`、残るrepoを固定commitの`--dependency`として[worktreeガイド](worktrees-guide.md)の手順で登録します。
開発runtimeでは、DataModelのIssueはCore・Mod・`.github`、CoreのIssueはDataModel・Mod・`.github`を固定commit依存にします。
ModのIssueはDataModel・Core・`.github`、`.github`のIssueはDataModel・Core・Modを固定commit依存にします。
ManagerのIssueで開発runtimeを併せて作る場合は、DataModel・Core・Mod・`.github`を固定commit依存にします。
正式版経路の必要repoはDataModel・Mod・`.github`で、変更対象以外を固定commit依存にします。
未登録の必要repoは自動追加しません。依存のdetached HEAD・固定commit・cleanとownerを照合し、変更repoのdirty入力は従来どおりhashへ記録します。
登録全repoを入力集合に含め、exporterもtask `.github`の入力として固定します。
登録にManagerがあればManagerもビルドします。開発版経路では登録したCombatCoreを検証・発行します。変更repoとして登録した場合も同じです。
`--manager`・`--with-core`で追加検証を要求する場合も、対応するrepoの登録が必要です。
開発runtimeではCombatCoreの登録も必要です。発行した完全座標と同じbuild UUID内のMaven/coreを、
Modの`combatCoreDevelopmentCoordinate`と`combatCoreDevelopmentRepository`へ渡します。
Core未登録時は発行前に拒否します。新たに発行するDataModelの一意な開発座標に合わせ、
同じtaskのCoreをビルド・発行し、その固定座標をModへ供給します。
Core非依存の旧Modは開発runtimeの対象外です。
既存のCoreなしtaskは依存の後付けで更新できないため、[worktreeガイドの作り直し手順](worktrees-guide.md#coreなしの既存taskから開発runtimeへ移る場合)に従って新taskを作成してください。
開発経路では`dataModelReleaseVersion`・`combatCoreReleaseVersion`を空指定し、正式版の既定値を解除します。
通常の開発ビルドは共有開発SushiEricDataModelの動的参照を維持します。

### 正式ライブラリを使う場合

`--release-input-lock PATH`へ、`librarySelection`・`publicationEvidence`・`publications`を持つUTF-8 JSONを指定します。
`librarySelection`は`mode: release`とDataModel・Host・CombatCoreの完全GAVです。
`publicationEvidence`はDataModel/CoreのRelease添付`input-lock.json`原本2件の`path`と`sha256`、
`publications`は取得済みJAR/POM/Host runtime ZIP/POM/Core JAR/POMの6件です。
各成果物は`coordinate`・`path`・`sha256`・`extension`・`classifier`と、
`origin`の`mode`・`repository`・`sourceRepository`・`sourceCommit`・`evidenceSha256`を指定します。
パスは絶対パス、ZIPのclassifierは`runtime`、他は空文字です。hashは実bytesから計算します。

captureは既存gh認証でRelease添付原本を取得し、入力とのbyte一致とタグの最終commitを照合します。
対象は正式版DataModel/Host 0.3.0・CombatCore 0.1.1以降の監査可能な版です。
DataModel 0.2.0・CombatCore 0.1.0、正式/開発の混在、原本欠落・hash違い・タグ不一致を拒否します。
検証済み成果物（従来6件、PG版はCore moduleを含む7件）と原本をtaskのUUID別Maven配下へコピーし、source lock v2をModへ渡します。
Mod側はPR #630の確定実装を使用し、正式版の選択propertyと`runtimeSourceLock`でdescribe/exportします。
正式版のhelper実行では`--manager`・`--with-core`を併用しません。
Managerを登録したtaskは正式版経路の対象外です。Coreソース登録・再発行は不要です。

`prepare --release-input-lock PATH`で保存した入力は`freeze --prepared-id ID`へ引き継ぎます。
旧runtime v1/v2のfreezeには独立供給の`--managed-profile`が必要です。
PG正式版の段階freezeは`--managed-profile`なしでも実行できます。S2以降は固定Modのv2候補も指定でき、旧v1候補は拒否します（[PG承認契約](postgresql-context-guide.md)）。
PG入力では6件のpublicationsに加えて管理側の`postgresqlCoreModule`を指定します（[欄の契約](postgresql-bundle-guide.md)）。

```text
python3.12 -B scripts/build-dev-runtime.py prepare --task-root TASK_ROOT --owner OWNER --store STORE --release-input-lock PG_INPUT_LOCK
python3.12 -B scripts/build-dev-runtime.py freeze --task-root TASK_ROOT --owner OWNER --store STORE --prepared-id BUILD_ID
```

このPG手順は固定bundleを出力するだけで、管理起動の承認・PG割当・startを実行しません。
prepare後の原本・成果物・レシピ変更も拒否します。検証でトークンを表示・保存しないでください。

## Gradleとの境界

- SushiEricDataModel/Coreの`publishDevelopment`はtimestampとUUIDで座標を作り、atomic claimで同座標の再発行を拒否します。成功した完全座標は`build/development-publication.properties`へ出力します。
- consumerには`-PdataModelDevelopmentRepository=PATH -PdataModelDevelopmentCoordinate=GROUP:MODULE:VERSION`を渡します。SushiEricDataModelのMod用・Editor用成果物を取り違える指定と正式版指定の併用は拒否します。
- Modの`describeDevRuntime`はLoomの実際のJavaExecからmain class、全classpath、JVM/プログラム引数、起動設定を取得します。配布jarから起動方法を推測しません。
- Modの`exportDevRuntime`は取得したレシピをbundleへ変換します。手動呼出にはビルド前に取得した`runtimeSourceLock`、`runtimeArtifactStore`、`runtimePython`を明示します。標準のexporterは兄弟の`.github/scripts/export-dev-runtime.py`です。
- exporterはJVMを起動しません。GameTest/実機実行は固定bundleを使う管理CLIの責務です。[runtime制御](runtime-control-guide.md)と[GameTest](gametest-guide.md)を参照してください。

## 固定する入力と出力

commit、dirty binary patch、全tracked入力hash、未追跡入力hashとその実体を記録します。
ignoreされた実行データ・build出力・秘密情報を入力へ混入させないでください。外部のinit script等による暗黙のビルド変更は使用しません。
公開前にGit入力・コンパイル前の依存・コピー元の全ファイルを再照合します。変更中の入力では公開しません。
SushiEricDataModel/CoreのPOM/JAR、処理済みmain/gametestクラス・resource、Minecraft/mapping/依存Mod、
解決されたLoom本体とplugin依存、Gradleのlib、JDK全体をコピーします。
JDK等にリンク・特殊ファイルがある場合も自動でたどらず拒否します。

`runtime.json`にはschemaVersion 2（PG正式版は3）・dataModelCoordinateの完全座標・ツールの実バージョンとSHA-256を保存します。
LoomがSNAPSHOT指定でも解決された実体を固定し、次回起動時にネットワークから解決し直しません。
起動プロファイルはserver/GameTestを分け、GameTestクラスを通常serverのclasspathへ追加しません。
サーバーで読まれないclientのassets設定は除外します。起動設定の外部パスは明示adapterでbundle/runへの相対参照へ変換し、未知の外部パスや環境変数は拒否します。
作成したOS/アーキテクチャ専用のbundleです。別OSへの転送は想定しません。

artifact IDはmanifestから計算するSHA-256です。COMPLETEと全ファイルのサイズ/hashが一致するbundleだけを起動可能とします。
既存artifactの上書きはしません。失敗した`.staging-*`は診断用に保全し、成功扱いしません。
bundleのJDKを含めてartifact領域から実行でき、元のworktree、build、Gradleキャッシュを実行時に参照しません。
Javaの長いclasspathはrun側のargfileへ展開し、OSのコマンド長上限に依存しません。
`launch_command`は起動設定だけを展開し、JVMコマンドを返します。
既定はrun/.launchを新規作成し、`auxiliary`を渡すとrun-id専用の別pathへ出力します。
cwd/world/configを変えず同世代を再起動できます。既存の補助path・bundleは上書きしません。
bundleの内部へ実行データを置けませんが、generation/runtimeの配備は許可します。
通常Mは承認済みexact Profileと全7管理property、GameTestは既5項目です。プロセス開始・正常停止・保存証跡は
[runtime制御](runtime-control-guide.md)の責務です。

## runtimeのversionと切替

新規freezeは全開発版の`recipeVersion: 2`/source lock v1、正式版の`recipeVersion: 3`/source lock v2を受け付け、`schemaVersion: 2`を出力します。
正式版でもFabric/Loomの`development`は`true`です。
DataModelのMod用JARとPOMは双方必須で、コンパイル前の`dependencyInputs`へSHA-256を記録します。
正式版は全成果物と原本2件をすべてcompile前に固定し、recipeとsource lockの監査欄を照合します。
PG版の識別と実行制限は[PG bundleガイド](postgresql-bundle-guide.md)を参照してください。
bundle内の`inputs/source-lock.json`と`inputs/publications.json`へ由来を含めて保存し、bundle再検証で照合します。
原本・成果物のbundle内パスは相対パスです。起動前の検証は固定byteだけで実行します。
`sources`には`SushiEricDataModel`と`SushiEricServerMod`を含め、旧提供元名やキーを混在させません。

保存済み`schemaVersion: 1`のbundleは、旧`commonCoordinate`・Common入力記録をそのまま検証・起動できます。
旧recipeの新規freeze、旧propertyへのfallback、bundleの再書込やartifact IDの付替えは行いません。
snapshotは同じartifact ID・layout IDのbundleへだけ復元でき、v1 snapshotを別artifactのv2へ変換しません。
切替時は対応済みrepoの確定commitで新bundleを作り、新bundle用の世代を初期化して起動・保存を検証します。
既存bundleと対応snapshotは保全し、新bundleへ旧snapshotを直接復元しないでください。

## ビルド記録とMavenの明示回収

helperはビルドUUIDごとに`worktrees/<task>/maven/<UUID>`へ発行し、task外の`worktrees/.build-records/<task>/<UUID>.json`へ開始・成功・失敗を記録します。
成功は完成bundleの全hash、manifest hash・artifact ID、発行コピーと入力の再照合後に確定します。MavenのPOM/JAR以外のmetadata・checksum・claim・空dirもinventoryへ記録します。
exporterはfreeze成功後にsource lockの拡張子を`.receipt.json`へ置き換えたreceiptを新規作成します。既存receiptは上書きせず拒否するため、直接exporterを呼ぶ場合も新しいsource lock名を使ってください。
receiptだけでは成功記録になりません。失敗・開始途中・記録のない古い出力は推測で回収しません。

worktree削除後、現在の登録ownerで候補を確認し、返されたUUIDと候補hashを明示して一つずつ回収します。成功記録のownerは開始時の監査情報であり、正規の引継ぎ後は現在ownerを指定します。

```bash
python3.12 -B scripts/collect-task-maven.py --workspace-root /workspace --task-id issue-123-a --owner codex-session-a --dry-run
python3.12 -B scripts/collect-task-maven.py --workspace-root /workspace --task-id issue-123-a --owner codex-session-a --build-id <32桁UUID> --candidate-hash <dry-runの64桁hash>
```

dry-runはUUIDごとの候補hashまたは保持理由を返します。実回収は`REMOVED`のtaskで、成功記録・完成bundle・コピーpublication・全inventoryが一致するUUIDだけが対象です。
同じbuild lockを保持し、owner/state・記録・bundle・inventoryを削除直前にも再照合します。リンク・特殊file・未知の追加file/dir・改変は拒否し、bundleとMaven候補の包含関係も両方向で拒否します。
削除するのは選択UUID配下の記録済み通常fileと空dirだけです。task/Maven親、`.build.lock`、registry、Git、artifact、snapshotは残し、自動GCは行いません。
Windowsは祖先dirを保持し、通常fileの固定パスとhashを同じhandleで確認して、そのhandleへ削除を指定します。POSIXはdir FDを固定し、leafをprivate quarantineへ移してinode/hashが一致したものだけを削除します。
途中失敗は`COLLECTING`のまま保全し、自動復旧しません。POSIXで差替えを検出したfileはUUID内の`.maven-collect-*`へ残ります。個別に保全状況を確認してください。
この手順は登録ownerとbuild lockに従う協調作業を前提にします。

## 検証境界

```bash
python3.12 -B -m unittest discover -s scripts -p 'test_*.py' -v
```

合成runtimeの単体試験はhash・パス除去・入力変更・欠損/改変の拒否を確認します。
build helperの試験は、変更repoと固定依存の検査、未登録依存・owner・dirtyの拒否、登録Manager/Coreを含む入力固定、helperコピーの事前拒否とexporter入力の一致を確認します。
一時Gitと合成Gradle出力の成功を実Gradleの結合ビルド成功として扱いません。実結合は対応repoの確定commitが揃ってから別途実行します。
実際のLoom bundleからのGameTestは別途実行し、起動と開発専用定義の登録を確認します。
`scripts/check-runtime-bundle.py --bundle PATH`で再照合し、`--game-test-root PATH`も指定した場合だけ
新しいrun-idでGameTestを実行します。通常サーバーは起動しません。結果XMLとconsole.logはこの実行領域へ残します。
実SushiEricDataModelの並列発行試験は、`SUSHIERIC_DATAMODEL_GRADLE_SOURCE`に対象SushiEricDataModelのパスを明示して
`test_gradle_publication.py`を実行します。二つの独立コピーへ異なるresourceを追加し、並列発行後に両consumerの完全座標と内容を確認します。
通常の単体試験ではこの重いGradle試験をスキップします。
Windowsでの結果はmacOS 15の運用適合・停電耐久性の証明ではありません。

## 固定DB Host配布

新規bundleは同じDataModel発行版のHost runtime ZIPとPOMを発行lockへ記録し、`adapter/host.json`と全展開fileをartifact hashへ含めます。配布内DataModel JARはModの固定入力JARとbyte一致を必要とし、公開entrypointは`HostAdapterCli`だけです。`host_adapter_command`はbundle内JDKとclasspathだけを選び、作成OS/architectureの不一致、未同梱、差替えを拒否します。本文や秘密をcommand lineへ追加しません。

保存済みruntimeの通常検証契約は維持しますが、Host配布がないbundleからDB adapterを実行する代替探索は行いません。Host CLIの管理root拒否は維持し、稼働管理DBは所有Mod JVMの型付きManagement要求へ仲介します。停止中OFFLINE ownerとrun-state/snapshotの接続は後続#64の責務です。

## 固定DB proxy配布

現在の`.github`を入力に含む新規bundleは`adapter/proxy.json`と専用Java helperを収録します。公開Data/Mod DTO・serializer・codecをJDK 21でコンパイルし、Java source、生成JAR、コンパイラー、Modの解決済みKotlin/serialization/Data依存GAV、codec classdirの全classfileを既存artifact collectionへ固定します。Host CLI用classpathは分離し、proxyへ混在させません。同一DataModel JARのbyte一致、依存の一意性、作成OS/architecture、全classpathのhashを作用前に検証します。JAR manifestの外部Class-Pathと、classpath区切り文字を含む要素は拒否します。

`proxy_command`はbundle内JDKと固定main/classpathだけを使います。未同梱の古いbundleは通常の検証・API/FS動作を維持しますが、新DB入口で代替helperを探索しません。1writer/1socket、本人登録、要求上限、UNKNOWNと終了証明は[writer契約](writer-guide.md#db専用writer)に従います。固定helperの生成・公開codec互換・自己所有loopback試験と、実Mod/DBへの結合は別の検証です。

## M/serverの明示候補

この節は旧runtime v1/v2用です。PG版では上記の正式版手順を使い、候補を渡す場合はv2を指定します。

`export-dev-runtime.py`の任意引数`--managed-profile PATH`には、既exact Profile v1の完全なUTF-8 JSONを指定します。
encoding、完全environment、管理property等を含む明示入力で、部分設定からの補完や承認済みprofileの生成は行いません。
Windowsの通常launchが使う`mbcs`は実ACP依存であり、候補の`utf-8`又は`windows-31j`を自動選択する根拠にはしません。
exportのLoom明示envと候補の完全envは別の入力です。候補で明示した空mappingも、実process環境の監査結果を意味しません。

```text
python3.12 -B scripts/export-dev-runtime.py --recipe RECIPE --source-lock LOCK --store STORE --managed-profile PROFILE
```

既存receiptを再利用・上書きしません。ビルド前lockと現在の実recipeに一致する候補を用意してください。
従来の一括手順`build-dev-runtime.py --managed-profile PROFILE`は維持しています。新しい二段階手順では、まずProfileを渡さず`prepare`を実行します。prepareは一度だけpublish/describeし、新GAVとclasspath、準備IDを出力します。準備物はstore内の`.prepared/<build ID>`に保存され、上書きできません。

```text
python3.12 -B scripts/build-dev-runtime.py prepare --task-root TASK_ROOT --owner OWNER --store STORE
python3.12 -B scripts/build-dev-runtime.py freeze --task-root TASK_ROOT --owner OWNER --store STORE --prepared-id BUILD_ID --managed-profile PROFILE
```

独立に承認された完全Profileを用意してから、同じtask・owner・storeのfreezeへ渡してください。freezeは登録状態、source lock、recipe、公開物hashを再検証し、再build/re-publishせず記録済みexporterを一度だけ呼びます。準備記録はexport開始前に消費済みとなり、失敗後も再利用できません。やり直しは新しいprepareから行います。準備記録と診断用Maven出力はtaskの既存build記録・明示回収規約に従います。approvalとexpectedEvidenceは別途供給し、prepare出力から生成しません。
整合性検査・現在のtask登録確認で発生した例外は準備をINVALIDにしますが、KeyboardInterrupt等の中断は失効処理の対象にしません。失効記録の保存に失敗した場合も検査時の元例外を主例外として報告し、保存失敗をnoteへ添えます。
store/.preparedの準備記録・snapshotは自動GCしません。回収はtask ownerがtaskのbuild記録・artifact保全方針を確認してから明示的に行います。パス検証にはjunction/TOCTOUの既知制約があり、#64 R7と同様に同時の敵対的差替えまでは防ぎません。
未指定時は通常freezeのbundle内容を維持し、CLI出力は`managedCandidate: null`と未指定理由を示します。
指定したProfileの不足・不整合はfreeze失敗となり、候補なしの正常出力へ切り替えません。
旧bundleへ候補を後付けせず、候補を含むbundleは別artifact IDになります。候補不在の保存済みv1/v2 bundleの通常検証・launchは維持します。

候補は`launch/managed-server-candidate.json`へ元JSON bytesのまま保存し、既`runtime.files`のsize/SHA-256とartifact IDに束縛します。
候補へartifact IDや新しいmetadata fieldは加えません。native/archive由来が未対応でも値を推測して埋めません。
main/classpath/argsはexportと同一、DLIとremapはFreezerが実際に保存したUTF-8 bytesの内容だけを使います。
DLIの`${run}/.launch`から`${auxiliary}`への置換以外に本文を生成せず、remap欠落をclasspathから補いません。

元JVM列は順序と値を維持し、DLI補助pathのslot置換だけを行います。
追加可能なのはProfileに明示した7管理property、`-XX:+DisableAttachMechanism`、`java.io.tmpdir`、任意の`org.sqlite.tmpdir`の既tokenだけです。
値なしのJVM system propertyは、キーが空でない`-Dkey`に限りProfileへ追加できます。元の引数文字列を維持し、管理propertyには値が必要です。
元引数の欠落・上書き・順序変更や、それ以外のheap/native設定等の追加は未対応として拒否します。
元recipeに含まれる引数がこの照合に通ることは、意味上の許可やnative閉包の承認ではありません。

`validate_bundle_managed_launch(bundle, context, observed)`はbundle全検証と候補の元bytes照合後、callerが独立に渡す既Context/Observedを`validate_managed_launch`へ渡します。
Observedのargv/cwd/envと3補助file bytesを候補自身から作るAPIではありません。Contextのbundle/runtimeManifestは指定bundleへ束縛します。
候補が存在しなければこの候補専用入口を拒否し、通常launchへfallbackしません。
P正本Context/native本人と独立承認の供給は通常supervise/startへ接続しています。具体Profileの承認、Fabric追加code閉包、JNA/SQLiteの実load由来、実サーバー・OS別受入の完了を示しません。
診断のCOMCTL/conhost例外を製品へ流用せず、通常launch・startgate・Data-v2世代拒否の条件は変更しません。

関連確認は`test_runtime_bundle.py`、`test_managed_profile.py`、`test_task_maven.py`で行います。
合成bundle/独立入力/CLIの確認であり、実JVM・native・OS受入の成功とは区別します。

## 通常管理起動へ渡す境界

Profile v1 candidateの固定位置・元UTF-8 bytes・既7管理propertyと、
Pがdescriptor/listenerをM生成前に用意する契約は、
[通常管理起動の共有合意](mod-control-guide.md)に従います。
通常Pのsupervise/startがこの境界へ接続します。candidateやbundleの検証から承認を生成せず、
運用者の承認入力とhashをPが保持し、exact argv/environment/補助bytesを所有M起動へ接続します。
wire ACKはMのManagement受付許可、通常startの完成は既STARTED proofと実listenerのP照合後に分けます。
既`freeze`/`validate_bundle_managed_launch`が承認・実起動・通常readyを実証したとは扱いません。

通常接続の`codeSources`は、固定Knot登録search sourceと指定launcher anchorの実出典を
独立bundleへ対応させる限定保証です。全JVM/全loader/未観測loaderや全期間不変は保証しません。
論理origin/id、nested/directory/privateTmpの独立出典、UNKNOWN拒否は
[共有合意のcodeSources domain](mod-control-guide.md#codesourcesの承認観測domain)に従います。
Mの観測配列から承認側expectedを作らず、candidate存在を承認へ昇格させません。

PはM生成前に、descriptorの同run専用leaf直下へ互いに重ならないauxiliary/privateTmpを用意し、
独立context11値と補助3file原bytesを固定します。Mのnative cwd/argv・owned argfile抽出は候補観測であり、
options/descriptor/root/専有leafへの束縛と再生成raw完全一致を経て照合します。
[配置と所有寿命](mod-control-guide.md#同runの補助fileprivatetmpと所有寿命)に従い、
transport closeを削除許可にせず、失敗/終端不明はownerが保全します。
Freezerはこのrun用directoryやcontextを生成せず、既通常launchの5property/mbcsをこの接続へ流用しません。
実装・合成試験と、具体Profile/native集合の独立承認・実P/Mの通常起動停止・OS別受入は区別します。
