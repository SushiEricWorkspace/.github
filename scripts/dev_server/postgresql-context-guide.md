# PG参照・承認profileと秘密slot（S2）

正本は.github#148の2026-11-26案Bコメント、#147のDESIGN §11〜14、固定DataModel 0.4.0とMod `2335dc115cdee834a287bf8b6663ff29bdfda14d`。運用port、deployment、DB/role名、secret/passfile配置、TLSは必須の独立入力とし、fixtureの値を既定値へ転用しない。

## 非秘密参照

`postgresql_context.approve_context`はMod descriptor v2（storageContractVersion=2）の`database`を、Dataの`PostgresRunBinding`の9項目と一致させる。connectionReference、deploymentUuid、databaseUuid、worldUuid、generation、worldRoot/worldIdentity、ownershipDirectory/ownershipIdentityを保持する。world/generationはdescriptorと一致し、所有境界はworld・instances・snapshots配下へ置けない。

generationを切り替える呼出元は`require_same_world(previous, current)`を使い、同worldのUUID・所有directory・実測identityを維持する。新DB/generationになっても所有境界を取り直さない。実体identityの取得、Dataのadmission、M/H/maintenance本人によるOS lock取得はS3/S4/#64の責務であり、文字列の照合成功で代用しない。Registry sqlite3と既存generation記録はS2では変更しない。

settingsはDataの公開`PostgresOfflineLookupSettings` format 1をそのまま読む。descriptorの`postgresSettingsSha256`は元UTF-8 bytesへ一致させる。bindingとconnectionは要求から作らず、運用者の固定登録から独立に渡す。shop、割当operation/request、容量確認hashを保持するが、receiptの実在・容量の有効性はS3で検証する。秘密本文はDTO、bundle、Registryへ入れない。

## exact profileと固定Mod vector

`validate_managed_launch`は旧v1に加え、固定Modのprofile v2/storageContractVersion=2を受け付ける。v2は既存slotに`postgresSettings`を追加し、`-Dsushieric.postgresql.settings=${postgresSettings}`を必須とする。`org.sqlite.*`は拒否する。既存のtoken制限、完全一致、JNA/privateTmp/java.io.tmpdir、attach禁止は維持する。

PGの`freeze --managed-profile PROFILE`はv2だけを`launch/managed-postgresql-candidate.json`へ保存する。候補は実exportのclasspath・JVM引数・DLI/remapに一致する必要がある。候補なしのfreezeも可能。旧runtimeへv2、PGへv1、旧候補の混入は拒否する。候補収録は承認や起動許可ではない。

固定Modの`mod-control-vectors-v3-pg.json`を原文で収録し、LF原本SHA-256 `586c97feac6ea9fb84b46b7ac9f5cdba85c24afa70f26e0bacfb05702d90db3e`で照合する。Windows/Darwinのdescriptor/settings/profileとPRE/GRANTを消費する。PGはwire3で、旧wire1/wire2の入口・承認を流用しない。S4作業中のBOUND/SAVE相関はこの固定vectorを検証する。WindowsのnativeSourcesは固定Modの全module FILE集合を正本とする。S4では後述する固定JNAと独立JDK閉包に承認を結ぶ。M実測から期待配列を生成しない。Darwin arm64は後述の独立FILE/cache承認を要求し、承認なしでは通常PG入口を拒否する。

## 作用前受付API

`postgresql_secrets.approved_inputs`はcontext managerである。呼出元は固定descriptor原文、settings_root/settings_path、独立binding/connection、固定passfileと要求側requested/requested_passfile、親environment全体、保護すべきdata_roots（bundle/snapshot等を含む）を渡す。managementRoot/world/shopはAPI側で必ず追加する。

1. `validate_libpq_request`で構造化接続要求と固定slotを完全照合する。URI/conninfo、percent encode、複数host、非数値loopback、未知property、別DB/role/passfile、親PG*環境をfile読取より先に拒否する。親PG*を黙って削除して続行しない。
2. 外部settings slotを保持して読み、descriptor hashと独立承認を照合する。
3. root外のsecretと単一対象passfileを同時保持し、非秘密settingsのコピーだけをyieldする。passfileはhost/port/db/role完全一致の1行で、wildcardや追加行を認めない。UTF-8の空白・colon/backslashは変更しない。CR/LF/NULを含むsecretはlibpq表現不可として拒否し、trimしない。
4. scope正常終了時にも同じfile/親の実体と権限を検査し、失敗時は例外を返す。例外時もhandle/fdを閉じ、設定や秘密の生成・ACL修復・削除を行わない。

M用の`approved_launch_inputs(root, context, observed, descriptor_raw, **approval)`は上記引数を受け、先に固定PG bundle/exact profileを検証する。artifact/runtime hash、descriptor原文hash、instance/generation/startNonce、generation root、postgresSettings slotを同じ承認へ結ぶ。読取scopeの成功をDB接続・start gateの許可へ読み替えない。

分離拒否はcontractsのNFC/casefold方針を共用し、大小文字・Unicode別表記も同じ領域として安全側に拒否する。一方、指定root内への読取許可とsecretRoot/secretFileの包含には、元のOS形式のパス制約を使う。正規化キーの一致を、別実体になり得る兄弟directoryへの許可に転用しない。DTOの元文字列と承認hashは書き換えず、実体identity照合とは区別する。

Windowsは既存の相対handle読取と保護DACL検査を再利用し、rootからfileまで本人所有・単一有効ALLOW全アクセスを要求する。INHERIT_ONLY、reparse、hardlinkを拒否し、祖先handleを保持して書込み/renameを拒否する。macOSは祖先をno-followで開き、root以下を本人所有0700/0600・拡張ACLなしとする。読取完了後のyield前とscope終了時に、fileパス・全祖先と保持fdの実体を照合する。OS制約・読取エラーは継続せず伝播する。

macOSの照合は検査時点の一致を示し、保持fdだけでpathnameのrenameを禁止するものではない。後続がpathnameを再openする場合、検証済みfdの利用又は利用時の実体照合が必要になる。S2のscope成功だけで接続を許可せず、S3/S4/#54の実利用境界で固定Data reader等へ接続し受け入れる。

M受付は同じ処理内で直前に検証したmanifestをexact候補の照合へ渡し、bundle全体の検証を重複させない。公開のvalidate_bundle_managed_launch単独呼出しは従来どおり全体を検証し、戻り値も変更しない。

## 後続の実行境界と検証の限界

S2は接続注入の受付と秘密slotの保持まで。JDBCの構築・接続・DB前後照合は固定Data API、用途別割当はS3、実Mのprepare/start・Data相関はS4。pg_dump/pg_restoreの固定実行file/argv、子環境allowlist、`--no-password`、期限と実認証失敗は媒体/専用PG受入で接続する。ここで任意tool実行入口を追加しない。libpqの環境既定値とTLS自動読込もその際に明示制御する（[公式環境変数](https://www.postgresql.org/docs/18/libpq-envars.html)、[公式接続設定](https://www.postgresql.org/docs/18/libpq-connect.html)）。

snapshot由来restore/reset/templateとPGのlaunch_command/旧C/W/Host実行の拒否は維持する。#54媒体と#64の単一H限定entrypoint・認証生成/監督を実装しない。

Windows nativeではACL・親directory・hardlink・保持中の書込み/rename拒否を検証する。macOSではowner/mode/拡張ACLと保持fdを実fixtureでも検証し、実PG認証・実P/Mを別途受け入れる。fakeの認証失敗例外は保持資源の解放だけを確認し、実PG認証成功/失敗の代用にしない。


## S4作業中のWindows固定native

JNA 5.17.0の `com/sun/jna/win32-x86-64/jnidispatch.dll` を `native/jna/win32-x86-64/jnidispatch.dll` へ収録し、SHA-256 `5a7ff949f6d93d86491eb5b26b1cfc60051168a60622650224b89995ac420023` と元JAR/resourceを検証する。Windows PG candidateには次の3引数を要求する。

```text
-Djna.boot.library.path=runtime/native/jna/win32-x86-64
-Djna.nosys=true
-Djna.noclasspath=true
```

固定cwdはgeneration root、bundleはそのruntime directoryなので、boot pathはtokenなしの相対literalで表現できる。Modの未知propertyにtokenを増やさない。nosys/noclasspathは他のnative探索・classpathからの再展開を止める。java.io.tmpdirは従来どおりrun専有privateTmpとする。動作は[固定JNAの公式説明](https://java-native-access.github.io/jna/5.17.0/javadoc/com/sun/jna/Native.html)・bytecodeと専用JVMで照合した。JNAがprivateTmpに空directoryを作る場合も、そこからDLLを使うことは認めない。

candidateのJVM引数は実exportを保つ。値なしの `-Dkey` だけはJVM上同じ空値である `-Dkey=` に明示し、Modの固定property構文へ揃える。任意property・boot pathへの変更を許可する正規化ではない。

Windows freezeはDLL・JDK・独立観測helper sourceを収録し、native観測は実行しない。閉包は凍結後に生成する外部の独立承認入力である。helperは固定Mainのworld準備前公開前処理・本人確認・ACL読取/network初期化までを独立に再現する。DLL filename列挙のpreloadやM観測配列のコピーは行わない。生成時には16GiB/100GiB確認と、今回のWindhawk除外済み連絡が必要となる。Minecraft server main・M制御入口・PGは観測helperで起動しない。

閉包は承認itemの `nativeClosure` に `version=2/platform/images/unapproved` として渡す。itemの既存artifactId/runtimeManifestHash、承認file全体の独立hash・private読取・P寿命でのdeepcopyに束縛する。bundleへ閉包を追記せず、MのPRE/BOUND配列から作らない。閉包なしでは完全bundleでもM承認を拒否する。

観測sourceは固定JDK、固定JNA、実System32、限定WinSxSと下記Defender platformに限定する。分類不能moduleはunapprovedへpath/理由だけを記録し、承認画像には含めない。外部FILEをOS sourceと宣言する入力は拒否する。世代配置後に `expected_native(bundle, nativeClosure)` で各FILEを親handleと共に読み、固定bytesと配置先volume/file IDから期待集合を構成する。独立承認itemのnativeSourcesはこの集合と完全一致する必要がある。JNAというID名だけでは承認しない。閉包外の旧SQLite nativeも期待集合・実測双方で拒否する。

画像FILEのOS依存には複数hardlinkがあるため、その読取だけは既存transportのmetadata検査にimage modeを使う。秘密・control fileの単一link/DACL条件は維持する。Darwin arm64の承認は下記の独立FILE/cache経路を使う。

## S4のGameTest設定slot

固定ModのgameTest exportにある `-Dsushieric.postgresql.settings` は、宣言された絶対runDirectoryの直下 `postgresql.json` と一致する場合だけ `-Dsushieric.postgresql.settings=${run}/postgresql.json` に分類する。重複・別root・sibling・相対path・traversal・未知token・通常server/旧layoutへの混入は拒否する。propertyを削除せず、元設定fileの内容は読取もbundle収録も行わない。

この変換は実行許可ではない。元の限定PG fixture準備を代行せず、frozen GameTestの汎用launch入口はPG start gateで拒否を維持する。設定fileの存在だけを、限定PG準備・接続・正常保存の証拠へ読み替えない。今回の実M受入対象は通常NEW_GAME serverである。

## S4の世代とCONNECT

P内部で `RuntimeControl.configure_postgresql(instance, backend, game_profile, capacity_approval=..., prepare_timeout_seconds=...)` を登録する。backend・game profile・容量承認・期限は管理要求から受け取らず、運用者の独立入力とする。値の既定化は行わない。

prepareはS3のCOMPLETED NEW_GAME receiptと元token、request/capacity hash、正確なDB/generation予約集合から開始する。I/OはRegistry tx外で行い、元lease/epoch/run/generation、prepare/割当fingerprint、receipt・予約集合を切替前後に照合する。成功でgeneration予約だけを消費し、DB予約と不変receiptを保持する。応答喪失・途中変更ではtarget/記録を残してRECOVERY_REQUIREDとし、自動再実行しない。

startは公開Dataの所有lock/正常記録、元DB OID/owner/tablespace/cluster、容量の現在量と確認期限を再照合する。認証済みHELLO後に既存startup guardで元start fingerprint・artifact予約・writer drain・gateを前後検査し、元DBをtx内でも照合してCONNECTを解放する。attempt/confirmedをrun control leafへ記録し、SQL結果不明や記録後の失敗を未適用として再送しない。CONNECTが確定したか不明なtargetも削除せず保持する。

停止の閉門と正常保存の読戻しは元DB/run/gate/期限へ結ぶ。容量承認の期限切れで既存Mの安全な停止を妨げず、公開正常保存記録の元save requestを保持sessionの原文へ一致させる。新規開始は容量確認の有効期限内だけ許可し、確認書の差替え/再発行機能は追加しない。

Windhawk除外済みの連絡後に独立閉包を再生成し、実P/Mのprepare/start/保存/停止/再起動・live writer/dirty拒否を受け入れる。設定変更・停止・他者processへの作用は行わない。


### Windows side-by-side assemblyの独立承認

System32の許可条件は維持し、実GetWindowsDirectoryW配下WinSxSのassembly directory直下FILEだけをwindows-sxs出典で個別記録する。directory名のarch/name/publicKeyToken/versionを同名Manifests manifestのidentityと照合し、manifest hashとnativeの正規path/SHA-256/volume ID/FILE IDを閉包へ束縛する。WinSxS全体・directory・wildcardやfilenameだけの許可は行わない。OS更新でassembly versionが変われば閉包の再承認が必要になる。

Java builtinの独立期待値は正式bundleのjdk/release由来完全version・java/release hash・固定homeへ結ぶ。codeSourcesはjava-runtime/java/java-homeの予約tuple、Java modは当該feature版とsourceIds=[java-runtime]だけを要求し、別JDK・予約値流用・他modへの混在を拒否する。実Mの観測配列を期待値へコピーしない。

## wire3 native許可リストとDefender出典

wire3のPRE_ADMISSION・BOUNDのnativeSourcesは各々非空で、独立expectedEvidence.nativeSourcesの部分集合を要求する。id/origin/identityの全fieldが一致し、両側のid重複は拒否する。期待集合の余剰と両checkpoint間のnative集合の増減だけを許し、他fieldとPRE/BOUNDの不変は完全一致を維持する。wire2は従来の完全一致である。Darwin vectorのpure照合は実起動承認ではない。実起動には下記の独立native承認を要求する。

DefenderはSHGetKnownFolderPath(FOLDERID_ProgramData)の実root直下Microsoft/Windows Defender/Platform/<単一version directory>/の直下通常FILEだけをwindows-defender出典として許す。reparse・複数hardlink・ProgramDataと別volume・下位directory・他製品を拒否し、個別path/SHA-256/volume/FILE identityを承認itemのartifact/manifest hashへ結ぶ。更新でpath/hash/FILEが変われば再承認が必要で、自動追随しない。System32条件は緩めず、Windhawk等の出典外moduleは承認しない。

旧未公開preview承認recordは流用せず再生成する。未承認moduleを実Mが読み込めば部分集合違反で拒否する。新vectorのnativeAllowlistRejectionsも両checkpointで検証する。

独立承認fileは閉包と全sourceを含むため、ローカルIPCの64KiBとは別に既存wire3 bodyと同じ4MiBまでを同handle/private/hash検査で読む。通常IPCの上限は変えない。


PG管理停止はSTOP_BLOCK受信後600秒を上限とし、固定Modの前置境界240秒・保存finish240秒と終了確認の余裕を含める。呼出元のtimeoutSecondsやGame退出の元期限が短ければ、その期限を上限とする。起動待ちは300秒であり、Mod起動の共有240秒にJVM前処理の余裕を含める。期限超過を正常停止として扱わない。

## Darwin arm64の独立native承認

固定Modは2335dc115cdee834a287bf8b6663ff29bdfda14dを使う。固定JNA 5.17.0の
com/sun/jna/darwin-aarch64/libjnidispatch.jnilibをnative/jna/darwin-aarch64へ収録し、
SHA-256 70c9af22ba3ce12128881b4654422ce69a6f96fc238333731cf718601b536245と元JARを照合する。
PG候補はjna.boot.library.path=runtime/native/jna/darwin-aarch64、jna.nosys=true、
jna.noclasspath=trueを必須とする。JNAの探索順は[固定版の公式実装](https://github.com/java-native-access/jna/blob/5.17.0/src/com/sun/jna/Native.java)に基づく。
java.io.tmpdirは同runのprivateTmpを維持し、そこからのnative再展開を許可しない。

Mを呼ばない固定Main前処理の独立probeを使い、自己dyldの集合を二時点で照合する。
観測されたFILEは正式bundleの固定JDK/JNAだけを承認し、SHA-256と配置先のvolume/inodeへ結ぶ。
親fdを保持してNOFOLLOWで読み、読取後にも各path・保持fdの一致を確認する。
OS依存はOS_CACHE_IMAGEだけとし、実OSのcache UUID・path別image UUID・osBuildを再照合する。
cache索引の取得は[Appleのdyld API宣言](https://github.com/apple-oss-distributions/dyld/blob/main/include/mach-o/dyld_priv.h)に基づく限定helperで行う。
索引全体は照合用であり、独立probeで観測されなかったimageを期待集合へ追加しない。
出典外moduleはunapprovedへ記録するだけで、Mが読めばwire3部分集合違反で拒否する。

閉包・承認はWindowsと同じartifact/manifest hashとP寿命に束縛する。Mの実測配列は入力しない。
DarwinのFILEとOS_CACHE_IMAGEを混同せず、cache UUID・image UUID・osBuild又はFILEが変われば再承認が必要になる。
source/native承認の成功と、実M/PGによる起動・保存・停止・復元の実受入は別に記録する。
Macは既設Python3.12/JDK21/SDKを使い、task専用tmp・Gradle homeで6GiB/30GiBを丸めず比較する。
Darwinの完全envは、固定JDKの独立起動でOS由来の非秘密キーも観測し、承認profileへ値を固定する。今回の__CF_USER_TEXT_ENCODINGは独立起動と明示設定後の再起動で一致を確認する。M実測や親processの全envは継承しない。

Unix endpointは既存の固定管理root配下とし、103byteの上限を緩めない。
長いsource worktreeとは別に、運用者が確定した短い管理rootを使う。symlinkや任意endpointへの差替えで回避しない。

DarwinのPG世代コピーは、固定bundleの所有者実行bitをJDK/native helperに保持し、実行fileを0700、その他を0600にする。権限設定の失敗では世代を公開せず、割当と予約を保持する。
macOS arm64・26B131では、通常MのNEW_GAME準備・2回の起動/正常保存/停止、live writer/dirty拒否、実SQL/ACLと独立native集合の照合を受け入れた。RESTORE_EMPTYは既存S5と同じ限定媒体fixtureで検証し、その認証contextが合成である点は変わらない。
