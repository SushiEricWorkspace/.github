# Mod専用controlの先行wire契約（v1）

Refs SushiEricWorkspace/.github#64。これは構文・元bytes・要求応答の相関契約です。
既存supervisorのstart/stop、writer受付、Registry、管理CLIへは接続していません。
native peer認証、descriptorの安全な公開・読取、台帳の最新性・完全性、耐久readback、
再実行の安全性、Data admission、実world保存・終了を証明する実装ではありません。

## descriptor

JVM propertyは次の2個を使用します。

- `sushieric.managed.controlDescriptor`: 絶対path
- `sushieric.managed.controlDescriptorSha256`: descriptor原UTF-8 bytesのSHA-256

公開先は `<managementRoot>/manager/control/<runtimeRunId>/mod-control.json` です。
Pが新規作成して不変に保ちます。読取側は同じopened handle/fd上でsize・hash・通常ファイル・
link/reparse不在・owner・ACL/modeを検査し、parentとrootを固定する必要があります。
本parserはその実体検証を実装していません。

全項目は必須、未知項目は禁止です。

| 項目 | 型・用途 |
| --- | --- |
| version / purpose | 整数1 / `mod-control` |
| descriptorId | descriptor識別子 |
| managementRoot | 管理rootの絶対path |
| instanceId / leaseId / epoch / generationId | 固定枠・lease・整数epoch・世代 |
| runtimeRunId / startNonce | Pの起動識別。Data runUuidとは別 |
| artifactId / runtimeManifestHash | 固定artifactとmanifest SHA-256 |
| worldRoot / shopDirectory | generation配下の絶対path。shop末尾はData契約の`shop_data` |
| controller | Data `WorldProcessIdentity`のP本人 |
| endpoint | `{transport,address}` |

識別子は既Registry同様の小文字英数字・ハイフン、1～128文字です。
Windowsは`windows-pipe`と`\\\\.\\pipe\\...`、macOSは`macos-unix`と
`<managementRoot>/manager/control/<runtimeRunId>/mod-control.sock`を使います。
world名はserver.propertiesのlevel-nameに従い、parserで`world`へ固定しません。
実体・manifest・正しいshop配置はPが後段で照合します。未知のP/M本人情報を埋めるfallbackはありません。

## frameと共通envelope

1frameは4byte unsigned big-endian body長と、その長さの単一UTF-8 JSON objectです。
prefixを含め最大65536bytes、bodyは1～65532bytesです。切断・不足・連結frame・末尾JSON・
重複key・未知envelope/payload項目・未知version/purpose/type/phase・不正UTF-8/BOM・
孤立surrogate・非有限数・整数箇所のbooleanを拒否します。
余白を含む元body全体を保持し、整形して同要求へ置き換えません。
巨大writer集合は切り詰めず、frame上限を超えれば拒否します。

全envelopeは `version,purpose,type,phase,operationId,requestNonce,descriptorSha256,payload` です。
version=1、purpose=`mod-control`、typeは`request|response|error`です。
各往復で別operationIdを使い、応答は元operationId・nonce・descriptor hash・対応phaseに束縛します。
各response payloadには元request body（prefixを除く原bytes）の`requestBodySha256`が必須です。

| request phase / payload | response phase / payload（共通requestBodySha256に加える項目） |
| --- | --- |
| HELLO / owner | GRANT / management |
| BOUND / owner, management, statusJson, statusJsonSha256 | ACK / statusJsonSha256, worldUuid, runUuid, stateRevision |
| STOP_BLOCK / management | BLOCKED / management, registryRevision |
| SAVE_REQUESTED / management, requestJson, requestSha256 | COMPLETION / requestSha256, completion |

ownerはData `WorldProcessIdentity`、managementはData `WorldManagementBinding`の形です。
controllerはP、ownerはMであり、GUI writer-session本人やoffline C/Wへ読み替えません。

## startupの2往復

Pはnativeに観測した所有M・P本人・lease/世代・offline owner不在・新受付遮断・accepted drainを
照合してGRANTを作る必要があります。Mは`correlate_grant`でdescriptorとGRANTを照合したうえで
Data beginRunを実行します。この関数はnative本人認証の代用ではありません。

BOUNDは同じM本人とGRANT managementを含み、Data Runningの元`WorldRunStatus`を
`statusJson`文字列に保持します。P側は`correlate_binding`に認証境界で保持したM本人と
元GRANTを渡し、descriptor・P・lease/epoch/世代・world/shop pathを照合します。
ACKはそのstatusJson原UTF-8 bytesのhashとworldUuid/runUuid/stateRevisionを返します。
ACK前にManagementを開いてはいけません。runtimeRunIdからData runUuidを推測しません。

## stopとRequested

STOP_BLOCKとBLOCKEDのmanagementは元GRANT全体と一致させます。
初期drainSha256を書き換えた新bindingを発行しません。Pは新受付遮断をfinish/exitまで維持します。

Mは保存・全DBclose後のData `WorldManagedSaveRequest`全体を`requestJson`へ保持します。
Data参照契約は固定commit
`e5719b310da191abd6aa94c534dbb1d37f35c62d`（Data129）で、
serializerは`Json { encodeDefaults = true; classDiscriminator = "type" }`です。
既定値・null・Data sealed payloadのFQN discriminatorを省略しません。
FQNと合成vectorはソース契約から転記しており、Data serializer実行の証跡ではありません。

`statusJsonSha256`と`requestSha256`は各文字列をUTF-8へ戻した原bytesのhashです。
Dataの`status.sha256`は別のstate hashであり、Pythonの再serializeやsortで代用しません。
inner JSONも重複key・UTF-8・必要相関の型を検査します。
Data全モデルのschema、state hashの真正性、状態遷移の可否はData側とP実体照合に残します。

COMPLETIONのcompletionはData `WorldManagedWriterCompletion`の形であり、
request全体が元Requestedと構造・型まで一致し、wire requestSha256も一致する必要があります。
BLOCKED/COMPLETE/pendingCount整数0、全writer CLOSED、writer/childの非重複を検査します。
ただし空集合が正しいか、全件か、最新revisionか、snapshotIdが新規か、元Runningから正しく
進んだRequestedかはparser単独では証明できません。Pの正本との同transactionでの予約・
freezeとDataの最終検証が必要です。旧snapshotへ新challengeを差し替えた応答は、
元Requestedとの構造照合で拒否します。

GUIのwriter-session identityをDataの死亡必須集合へ入れません。
session CLOSEDとP所有proxy C/W・全childの実終了を別に観測し、履歴を削除して空集合にしません。

## error・同要求readback

error envelopeのphaseは元request phaseです。payloadは厳密に
`requestBodySha256,code,outcome`で、outcomeは
`REJECTED_BEFORE_EFFECT|PENDING|UNKNOWN`です。元要求との相関は成功応答と同じです。
`retryable`や新ID再送を許す項目はありません。

`same_request`は同ID/nonceを含む元frame bytesの一致だけを判定します。
結果不明は保全し、同要求のreadStatus/resumeへ接続する責務は後続です。
Requestedの返答が不明でも新prepare/challengeへ自動retryしません。
malformed/未認証入力へ成功相関を生成するAPIはありません。

## APIと共有vector

`mod_control_wire.py`は完成frameとdescriptor bytesを受け取るpure parserです。
受信timeout・分割read・OS peer認証・秘密/ログの扱い・応答発行を担当しません。
`decode_frame`の成功だけでadmitしてはいけません。

`mod-control-vectors-v1.json`をPython/Kotlin共用の固定fixtureとします。
`descriptorJson`、`requestJson`、`responseJson`は元UTF-8文字列、
`*FrameHex`はprefix込みbytesの16進表記です。
正常4往復、3種error、構文拒否、相関拒否を含みます。
Dataのstate hash・native identity・snapshot・台帳値は合成値です。
ACLやpeer確認を済ませたfixtureとして使用してはいけません。
単体試験は別途ちょうど64KiB/1byte超過、巨大集合、inner原文差分を検査します。

```powershell
py -3.12 -B -m unittest discover -s scripts -p test_mod_control_wire.py -v
```

後続P統合では既runtime/writer正本と同transactionで予約・遮断・revision・完全台帳を設計します。
start/stopの待機はinstance OS lockとDB transactionの外です。既4 worker poolへcontrol待機も共有すると
worker枯渇でhandshakeが進まないため、実接続には別bounded制御進行が必要です。
未接続の予約table・新daemon・汎用SQL/path・認証fallbackはこの先行成果に含めません。

## 原bytes正本とUUIDの先行接続

既runtime_operationsを使う未接続のMod専用readbackと、
検証済みData runtimeだけに適用するUUID境界は
[正本・UUIDガイド](mod-control-operations-guide.md)を参照してください。
native受付・台帳最新性・停止成功は引き続き未接続です。


## wire2 pure契約（未接続）

`decode_frame_v2`、`correlate_response_v2`、`correlate_grant_v2`、`correlate_binding_v2`、`same_request_v2`は外wire2専用です。descriptorは既version1、profile証拠はinner version1であり、v1や異版errorへのfallbackはありません。v1の関数・vectorは維持します。通常launch、native本人/peer/実ロード元、Data begin、journal、Management受付には接続していません。

Pが検証済み原本から作るcontextはexact `{descriptorJson, owner, management, expectedEvidence}`。descriptorJsonは元UTF-8文字列、expectedEvidenceはexact `{platform,jdk,profileSha256,codeSources,mods,nativeSources}`です。Mから受けた証拠をexpectedへコピーして承認してはいけません。管理Data境界のlease/generationはcanonical UUIDを要求し、旧32桁値を自動変換しません。

EvidenceのTextNは非空・NUL禁止・UTF8 byte上限（whitespace単独可）、既identity/binding/Data抽出のnotBlankとは区別します。各source/native/mod idとsourceIdsはstrict昇順で重複を拒否し、承認集合とorigin/identityを完全一致させます。Darwin OS_CACHE_IMAGEは同OS buildの承認cache/image UUIDを必要とします。

GRANTは元HELLOの証拠hash、ACKは元BOUNDの証拠hashをechoし、各応答/errorは元body全bytesのhashへ相関します。BOUNDの`pre_evidence_json`はcallerが元HELLOから保持した原文です。PREとBOUNDはcheckpoint以外の構造・集合・originが同一で、rawhash同一は要求しません。意味同でも別rawのrequestは同要求readbackではありません。

完成frameは4byteBE込み65536以下、body1..65532。innerの二重escapeとBOUNDのData status原文も含めて検査し、切捨て/分割/外部参照をしません。共有`mod-control-vectors-v2.json`と別境界vectorは合成値です。Data全モデル・serializer hash・最大status・実candidate収容・native/OS受入を証明しません。Data原文へEvidenceのexact-field/null拒否を再帰適用せず、既相関抽出とData側最終検証を維持します。

共有vectorのbodyHex/frameHexが元bytesです。表示用bodyUtf8やcandidate metadataはAPIのcontextへ渡しません。両言語のencoderをcanonical化する契約はなく、それぞれの原bytesをhashし相互decodeします。native/実profile/peer/台帳耐久性/停止成功/各OS受入は後続の結合・明示許可検証まで未完です。

## Mod専用native transport（caller未接続）

`mod_control_transport.py`は、run限定のdescriptor・native本人・raw frame I/Oの資源ownerです。
通常CLI、runtimeのstart/stop、wire要求の業務処理にはまだ接続していません。
WindowsとmacOSの専用fixtureで、echo・frame上限拒否・accept timeout取消終端の3ケースをそれぞれ確認しました。
固定699件のsuiteはWindowsが685成功・14skip、macOSが670成功・29skipで、両OSのCLI helpも終了code 0です。
確認範囲は固定入力の試験と既知の自己所有資源です。suite内部・全系譜・全資源の終端や実profile受入を証明しません。
既wire成功、旧runtime試験成功、同UID確認を未接続callerの受入へ読み替えません。

`ModControlTransport(instance_ids)`はinventoryの有限instance集合を受け取り、同instanceにrun枠を一つ持ちます。
`create(context, raw_descriptor)`はcaller固定のmanagementRoot、instanceId、leaseId、整数epoch、
generationId、runtimeRunId、controller（P本人）、descriptorSha256のexact contextへ原bytesを照合します。
本文から期待root/run/Pを採用しません。P本人を保持してから、固定parentに対する新規descriptorを作り、
同handle/fdのsize・通常file・nlink1・owner/権限・identity・原bytesを照合します。既存fileは拒否します。
Windows親directoryの本人比較はvolumeとFileIdを使い、可変のsize・archive属性・linksは本人に含めません。
毎回の通常directory・DeletePending無し・reparse無し・private DACL検査と、leafの全metadata/原bytes照合は維持します。

返されたendpointの`accept(expected_m_identity, deadline)`には、Pが生成・保持したMのData形式本人を渡します。
HELLOやdescriptorからM期待本人を生成しません。Windowsは同pipeのpeer PIDと保持process handleの
FILETIME/owner/host/boot、macOSは同socket fdのUID/PIDとnativeのsec:micro/host/bootを照合します。
既`runtime_process.identity`の一時handleやlsof実行を、そのまま保持本人の証拠にしません。

接続の`receive_frame(deadline)`は元frame bytesを返し、`send_frame(raw_frame, deadline)`は確認済み転送数を返します。
deadlineはmonotonicの絶対時刻です。macOSはselect復帰後、新syscallの前にもdeadlineを再照合します。
headerは4byte固定で受け、長さ取得直後にbody1..65532を検査します。
全frame上限65536はheader込みです。JSONの再serialize、切捨て、分割送信プロトコル、自動再送はしません。
同じ接続の並行I/Oを待ち列へ入れず拒否し、受信・送信の前後でpeerとdescriptorを再照合します。

run内の接続枠は一つです。資源はnative発行前に上位ownerへ強参照で登録します。
期限後のCancelIoExは取消要求だけであり、同OVERLAPPEDの終端までevent/buffer/pipeを保持します。
ERROR_NOT_FOUND、WAIT_TIMEOUT、IO_INCOMPLETEを終端とみなしません。
`TransportError.transferred`は当該frameの確認済みbyte数、`cancel_pending`は未終端資源の保持を表します。
未回収枠への新accept/createを拒否し、`reap()`は保持I/Oの終端だけを非blockingで確認します。
新thread/daemon/killや期限だけの回収はありません。constructor途中の資源もownerに残します。初期化はendpointの局所排他、acceptは公開前に取得した接続排他で守り、
close/reapは使用中の資源を回収しません。全体lockは辞書・shutdown受付の更新だけに限定します。
旧endpoint/接続の再closeでは同objectだけを外し、新run/接続を消しません。
closeが資源を消費したか不明なら単調UNKNOWNを保持し、同じfd/handle値へ自動再closeしません。
取消未終端は終端観測後だけ回収しますが、close不明は期限や同値再利用で正常化しません。
`close(deadline)`は受付を閉じて有限確認し、未終端・使用中・close不明ならFalseです。
callerはownerをsupervisor寿命で保持し、Falseを正常shutdownとして扱ってはいけません。

transportはRegistry/DB・予約・業務作用を操作しません。将来のP callerが、認証済み完成要求を
既`mod_control_operations.reserve`で短tx commitした後に業務作用へ進む責任を持ちます。
未認証/不完全frame/確定した予約前拒否には業務作用・新operation・成功相関を生成しません。
予約commit不明や未完了操作の送受信不明はcallerが同ID/rawへUNKNOWNを結束します。
既COMPLETED原responseの保存後に送達不明となっても完成正本を格下げせず、同要求readbackを維持します。
積極確認できた作用前拒否は既error契約へ従います。通常CLIへのcaller接続は未実装です。privateの先行受付は後述します。

mockはpartial read/write、header込み上限、context/peer差替え、descriptor実体検査、取消正常競合、
未終端資源・枠・constructor故障を確認します。DLL/socket/process/file-openは禁止spyで検査します。
実nativeの有限3ケースと両OSの固定suiteは、個別の明示許可で検証しました。実運用callerへの接続・総合受入は未完です。
新DB/schema/台帳、GRANT/Data begin、停止成功、profile承認は追加していません。
COMCTL/conhost等の診断例外も製品採用していません。

## P private startupとrun受付門（先行接続）

`RuntimeControl._managed_startup`は、Pが独立保持したexact profile原bytes、検証済みbundle、
独立Observed、descriptor/P正本context・expectedEvidenceを明示供給するprivate入口です。
通常startから自動転送せず、公開command・実起動・承認供給元・通常start迂回拒否は未接続です。
候補の存在・schema2・Data座標からprofileを採用せず、新承認recordやLEGACY flagは設けません。

native peer認証後のHELLOから元operationId/requestNonceへ相関するGRANTを生成し、
固定P managementと既wire2で検査して元bytesを既runtime_operationsへ保存します。
BOUNDは元HELLOのPRE原文とP正本へ照合し、検証RunningからACKを生成・保存してから送信します。
受信nonceでPのrun nonceを更新しません。ACK全bytesの送信後だけ同revisionをCASして
OPEN/RUNNINGを同短transactionで確定します。P runに保持した元start operationId/fingerprintと
同instance/lease/epochのartifact予約を照合し、その同transactionで元起動結果をCOMPLETEDへ保存して
当該artifact参照だけを解放します。runは参照だけ、start rowは既起動結果、wire rowはACK原文を保持します。
通常executeは専用descriptorに結束した門を完成させず、完成ownerをprivate callerに限定します。
保存・送信不明なら門を開けず、
同所有PENDINGの元起動だけをRECOVERY_REQUIREDへ保全します。COMPLETED原応答をUNKNOWNへ格下げしません。
OPEN/start完成commit後の返答不明で完成済み起動やACKを格下げしません。
`_managed_readback`は保持した認証sessionで同BOUNDを受けたとき保存ACKだけを返し、元startのPENDINGを
要求せず、門/revision/起動完成/参照解放を再作用しません。別run/旧世代・別原要求は拒否します。
同要求readbackは新IDでの再作用・自動再送の許可ではありません。
startupとreadbackは同sessionで同時に進めず、先行処理中は受信frameを消費する前に拒否します。
失敗時はmutation前に保持したP checkpointから元起動を保全し、wire原文の保全とは別transactionにします。
malformed/競合wireの保全不能で元startの保全を止めず、descriptor結束commitの返答不明も同じ保全対象です。

fresh Registry v6にはrunごとのlease/epoch/generation/nonce・門・revisionを保持します。
旧v4 DB/markerは拒否・保全し、自動ALTER、旧root再初期化や原本の書換えは行いません。
通常startは従来の起動proofと同transactionで門を開き、通常stopは既pending/claim保護を維持して
停止予約と閉門を同transactionで行います。門行欠落をOPENへ補完しません。

新writer-open/ioとDB acceptはRUNNING・未pending・OPENと同run/lease/世代/nonce/revisionを
予約transactionで再確認します。private managed stop予約は新受付をBLOCKEDにします。
同run/sessionの受理済みoperationに結束したfinish・DB記録・closeはSTOPPING/pendingでも完結でき、
終了済みsession・別run・旧世代への新admitには広げません。STOPPING中のCLOSED sessionは
同run/session・元close operationId/fingerprintのCOMPLETED応答読戻しだけを許可します。閉門をdrain・全保存・reap・全系譜終了の証明にしません。

制御進行は同期でinventoryのinstanceごとに1枠、未終端/不明資源と原入力はownerへ保持します。
DB/instance lock内でnative・FS・受送信待機をしません。新threadは追加せず、
実supervisorの4worker枯渇を解決した扱いにはしません。

局所検証はSQLite memory、合成wire/Profile、bundle I/O mockとnative adapter fakeを使用します。
受理済みDB drainは共有memory SQLiteの独立2connection・単一threadの5件でも確認します。
停止閉門後のfinish、別connectionから見た保存後ACK、close失敗時のrollback、
UNKNOWNの確定と格下げ拒否、CLOSED読戻しの無作用を対象とします。
これはtransaction順序・commit可視性の検証であり、同時write、BUSY、別process、OS耐久性の実証ではありません。
全750件はWindowsで736PASS・14SKIP、Macで721PASS・29SKIP、FAIL/ERROR 0とCLI help exit0をOSごとに確認しました。
実P/M起動・profile/native loadの実証・実OS startgate・旧root・全系譜/全資源の終端は未検証です。
前成果の両OS699件/native3成功を本変更の再成功へ読み替えません。

## 通常管理起動の共有合意とwire3接続

現行の通常callerは`mod_control_runtime.ManagedRuntime`です。以下の承認入力をsupervisor寿命で保持し、native所有descriptor/listener→7property/完全environment→HELLO/GRANT→M本人beginRun→BOUND/ACK→既STARTED proof/実listener→同transactionでOPEN/RUNNINGの順に進みます。ACK後ready失敗では起動予約・所有process・保存ACKを保持し、自動RCON/kill/再OPENを行いません。同接続の元BOUND原文だけは専用受信threadでACKを読み戻せます。

通常wire3はouter body 1..4194304B、profile証拠原文1048576Bまでです。inner適合とescape後outer適合を別々に検査し、native I/Oは65536B以下に分けます。descriptor/candidate/既IPCの上限を一括拡張しません。wire1/2の65536B frameは独立維持します。control台帳は元版と原要求/応答を保持し、保存済み終端をUNKNOWNへ格下げせず、旧行を移行しません。

停止は、P閉門→既受理writer結果の耐久記録/ack・proxy/全child実exit→RCONです。直接RCON/console/OS停止ではMが先にfreeze・未投入要求の作用前拒否配送・投入済みsettlementを行い、専用受信threadがSTOP_BLOCKを受けて同run予約へ合流します。共有4workerやmanaged-stopのdrain待機で受信を塞ぎません。既claim所有者の回収/解放を待ち、二重I/Oを行いません。BLOCKEDは全必要writerの元要求と実proxy/child exitの耐久記録を確認した後だけ保存して送信します。

ManagementのDatabaseContext/DatabaseHistory/MoneyHistorySaveResultは、同接続・元nonce・種別を照合した`rejectedBeforeEffect=true`だけを確定REJECTEDとします。商品応答の既作用前拒否もREJECTEDへ揃えます。false/省略、nonce/種別不一致、timeout/切断はUNKNOWNを保持し、CLOSEDへ変換しません。元結果の保存後にackし、close応答と実exit0/全child不在は別々に確認します。

Mの最終保存/DBclose後、元Runningのworld/run/世代/pathと相関するRequestedへ、同transactionの最新全件completionを生成・保存して送信します。control close後のData finishはM本人が行います。PはSTOPPED proof・所有M/全childの実exit0後に停止を確定し、次runまで閉門を維持します。直接停止も同じ終端照合を使い、公開stopとの競合で二重completeしません。DB proxy以外の外部writerについて必要なdrain/実終了証拠を持たない場合は成功を作らず保留します。

共有fixtureはMod commit `1b36b6e29a86244f1d2c67dda9709bf9bc0cf26d`のGit blobと同bytesです。`mod-control-vectors-v3-local.json`（73736B、SHA-256 `e515f795e9fc92849506c5389b19daad22cf086b3845bfcb9557d5f22f3c53b9`）、`management-stop-vectors.json`、`management-stop-trace.json`のbyte一致をunitで固定します。合成制御/実DTO proxy試験と、Windows S1〜S3・OS shutdown・Darwinの実受入は区別します。

この節は`.github#64`と`SushiEricServerMod#597`が後続で接続する境界を定めます。
現在の`RuntimeControl._managed_startup`は、明示入力のprivate経路でACK送信直後に
OPEN/RUNNINGと元startを完成します。通常wire3ではこのprivate入口を使用せず、
`ManagedRuntime`が通常ready後の完成まで接続します。
通常経路はwire3固定です。descriptor v1、Profile v1、Data DTOは維持し、wire1/2へfallbackしません。この節より前のwire1/2・private先行成果の記述は旧版の検証境界です。

STOP_BLOCKのwire operationと公開stopは別IDを保持し、既`reservations`の`stop:<元stop ID>`で親子を結束します。
直接停止が先なら同runの内部stop予約を作り、後着の公開stopはその耐久結果へ合流します。
停止確定と所有M/child終了照合は元stopだけが行い、合流要求は結果を読み戻します。
停止中の既受理DB回収・history-end・proxy closeは、同runのBLOCKED予約と所有M/Management待受を照合します。
MのSTOPPING proofを通常readyへ昇格せず、Minecraft/RCON待受が閉じてもManagementの実待受を必要とします。

### 起動時の承認入力

承認責任者は対象OS・管理rootの人間の運用者です。対象root・instance・artifactと、
exact Profileおよび既`expectedEvidence`のJDK/code/mod/native許可集合を明示承認します。
Pの入力媒体は、既supervise起動経路の`--payload-file`へ渡す読取専用UTF-8 JSONとし、
承認済み原入力のSHA-256を信頼する起動側から別指定する方式とします。
公式CLIは`supervise --root ROOT --payload-file INPUT --supervise-input-sha256 SHA256`で指定します。入力なしのsuperviseは貸出/GT等を維持しますが、通常startはM生成前にPROFILE_REQUIREDで拒否します。

起動専用入力は既fieldの`managementRoot`と`instances`を持ち、各要素を
`instanceId, artifactId, runtimeManifestHash, expectedEvidence`に限定します。
rootは`--root`・Pのroot実体・inventoryと結束し、instanceは同inventory内で一意、
件数と入力全体を既有限上限（inventory件数、64KiB）へ限定します。
artifactとmanifestは既固定bundleに照合し、対象外instance/artifactは受け付けません。
新しい承認台帳、承認ID/フラグ、サービス、通常startのpayload項目は追加しません。

入力の私設directory/leafは、Windowsではcurrent SID単独のowner/DACL、
macOSでは既UID・directory 0700/leaf 0600を要求します。親pathのlink/reparseを拒否し、
同handleで有限read・実体/size照合・原bytesのhash照合を行います。権限を自動修復しません。
PがcandidateやMの報告から計算したhashを、運用者の承認hashへ置き換えてはいけません。
入力不一致・欠落はM生成/GRANT前に拒否し、旧launchへfallbackしません。

Pは検証済み原bytesとhashを自身の起動寿命だけ保持し、通常startやMの報告からexpectedを採用しません。
読み込み後の入力file変更はP内の承認内容を変更せず、別artifactの自動採用やhot reloadもしません。
各P起動で再明示するのは信頼する起動経路の契約・運用責任であり、人間の毎回の物理操作や
同UIDの悪意あるコードへの耐性を証明するものではありません。具体Profile/native値の採用は別審査です。

### codeSourcesの承認・観測domain

既Evidenceの`codeSources`は、固定Fabric Loader 0.19.3の正規Knot targetの登録search sourceと、
指定launcher anchorの実出典をPRE/BOUNDで照合する限定保証です。`fabric-knot-target`は実targetの
parentが固定`KnotClassLoader$DynamicURLClassLoader`であることを確認し、public `getURLs()`を観測します。
`fabric-launcher-app`は実FabricLauncherBase/KnotのClassLoader objectとCodeSourceを使います。
Mod/Data/JNAの実Class anchorと実containerも対応確認に使い、candidate一覧や`getClassPath()`を実測にしません。

独立期待側は凍結bundle manifest・実jar bytes・固定loader/export入力と`fabric.mod.json`から集合を確定し、
MのHELLO/BOUND配列をコピーしません。Mは観測した実体だけを同handle/fd・hashで一意なbundle出典へ対応させます。
未観測jarをmanifestから追加せず、privateTmp内のbyte同一展開物も独立出典が一意な場合だけ扱います。
JarFSはbacking jar/宣言nested entryのbytes連鎖、directoryはmanifestの閉じたfile集合を照合し、
未知FS・出典不明・曖昧・実体不一致はUNKNOWNとして拒否します。runtime生成物の期待値をMから補いません。

論理`origin`は`bundle:<manifest相対POSIX path>`、nestedは`bundle:<outer>!/<entry>`です。
各segmentをUTF-8でpercent-encodeし、ASCII英数字と`-._~`以外を大文字hexで表し、`/`を区切りとして保ちます。
literal `!`/`%`もencodeします。実体照合後はmanifest表記を使い、Windowsの大小文字差を別originにしません。
既`id`は`SHA256(UTF8(loaderId + NUL + origin))`の小文字hex64文字です。これは承認や実体認証の代用ではありません。

URL登録はloaded class一覧ではなく、登録更新も原子的ではありません。全JVM/全loader、元Appのanchor外source、
未観測loader、BOUND後の追加や全期間不変を保証しません。bootstrap/platformのJDK classは既JDK欄で扱い、
架空codeSourceを作りません。互換Knot/別game provider/custom loaderは受入対象外です。
観測対象URL/anchor/containerが想定外loaderに対応すれば拒否しますが、未観測loaderへの登録の網羅検出ではありません。
PRE/BOUNDの変化・競合や独立期待を確定できないprofileはUNKNOWN/採用保留とし、拒否値を自動承認しません。
この限定保証の採用だけでnativeSources閉包、具体Profile、実P-M接続やOS受入を解禁しません。

### Mへ渡す固定入力

candidateはbundle内の`launch/managed-server-candidate.json`にあるProfile v1の元UTF-8 JSON bytesです。
既runtime manifestのsize/SHA-256・artifact IDと、承認済み`profileSha256`へ一致させ、再serializeしません。
Mは`runtimeManifest`のbundleを基準にこの固定位置を参照します。任意の候補探索や承認値の補完は行いません。
Pはinstance/runの予約とP本人を結束したdescriptor/endpointを、M生成前に用意します。
descriptorは`ROOT/manager/control/<runtimeRunId>/mod-control.json`の元UTF-8 bytesへ固定します。

通常の管理M/serverへ渡す管理propertyは次の7項目です。値はいずれもJavaの文字列です。

| property | 値の契約 |
| --- | --- |
| `sushieric.managed.instanceId` | 同inventoryのinstance識別子 |
| `sushieric.managed.generationId` | Data管理世代のcanonical UUID文字列 |
| `sushieric.managed.startNonce` | Pが当該起動へ生成した元nonce。Data run UUIDから推測しない |
| `sushieric.managed.proofPath` | 当該runの既起動proofの絶対path |
| `sushieric.managed.runtimeManifest` | 固定bundleのruntime manifestの絶対path |
| `sushieric.managed.controlDescriptor` | 上記固定descriptorの絶対path |
| `sushieric.managed.controlDescriptorSha256` | descriptor原bytesのSHA-256小文字16進64文字 |

部分指定を旧5項目の管理起動へ降格させません。管理引数のない通常起動とGameTestの既契約を混同しません。
Pは既Profileのargv/完全environment/3補助file bytes・argfileEncodingをexactに使用します。
親environmentやWindowsの`mbcs`/ACPから値を補完しません。新しい任意引数/環境変数の転送口は作りません。
Pは所有Mのnative identityと実際に渡した入力を独立に保持し、Mは実測証拠をwire3で返します。
Pの承認済みexpected集合をMへ渡して、その値を実測証拠として返させてはいけません。

### 同runの補助file・privateTmpと所有寿命

Pはdescriptorの固定親`ROOT/manager/control/RUNTIME_RUN_ID`を同run専用leafとし、
`auxiliary`と`privateTmp`をその直下の別々の専用子directoryへ限定します。子名は固定しません。
同一path・相互包含、別run/root、bundle/world/shopとの重複を拒否します。
既P正本に合わせ、`run`は`ROOT/instances/INSTANCE/generations/GENERATION`、`bundle`はその`runtime`です。
path構文だけで専有とせず、親を含むlink/reparse拒否、current SID/UIDのprivate権限と実体を照合します。

PがM生成前にこの配置を選び、既context11値とProfile原入力・hashを独立保持します。
descriptor/listener、2子directory、exact encodingの`java.args`/`server-launch.cfg`/
`server-remap-classpath.txt`の原bytesを先に用意し、完全argv/environmentで所有Mを起動します。
FreezerやMの報告から承認contextを逆生成せず、Pは自身の値とM本人を照合します。

Mはnative cwdを固定generationへ、native argvを固定bundle javaと唯一の絶対`@java.args`へ照合します。
その親をauxiliary候補とし、owned readした既byte quotingのargfile内の唯一の`java.io.tmpdir`をprivateTmp候補とします。
抽出値は自己承認せず、固定7property/options/descriptor/root・同run leaf・専有実体へ束縛してから、
Profileの再生成raw bytesと実argv/cwd/完全env/補助3fileを照合します。未知encoding/構文・重複・不一致は拒否します。
PRE/BOUNDで同じ責務を行い、二時点を原子的観測や同SID悪意コード耐性とは扱いません。

leaf/補助file/tmpは所有Mと当runのnative資源・保存/停止処理が使う間保持します。
transport closeやACK、timeout、期限切れだけから削除を許可しません。失敗・終端/close不明時は
当ownerが入力・原応答・予約と未終端資源を保全し、新runへ使い回しません。
削除は別の明示cleanup/GCで、同root/run/owner・M/利用者の終端・資源解放・保存/参照の完了を確認して判断します。
例外として、macOSで異常終了した旧runが残した一時待受ノード`mod-control.sock`単体は、Registry正本・不変descriptor・旧Mおよび所有グループのOS実終端を確認した上でSupervisorがunlinkし、`mod-control.json`や補助file等の証拠はそのまま保全します。
この仕様はcleanupの自動実行や、正常保存停止の実装完了を意味しません。

### ACKと通常readyの順序

1. Pは上記入力を検証し、元start/run/lease/epoch/generation/nonce、P本人、artifactを結束して閉門予約します。
2. Pはdescriptor/listenerを用意してMを所有起動し、実M本人を結束してHELLO/GRANTを相関します。
3. M本人がGRANTのmanagementでData beginRunし、元Running statusをBOUNDへ保持します。
4. PはACK原bytesを既wire台帳へ保存してから送信します。Mは相関済みACK後にManagement受付を許可できます。
5. MはPのRUNNING/start完了を待たず、通常起動を続けて既STARTED proofと実listenerを成立させます。
6. Pは同じ所有M、nonce、artifact、既STARTED proofと実listenerを照合します。ACK送信だけで通常readyとしません。
7. Pは同run/revisionと元start予約を再確認し、一度のtransactionでOPEN/RUNNING・元start完成・元artifact参照解放を行います。

新しいReady DTOやwire phaseは作りません。ACK前にPがManagement listenerを待つ順序や、
MがACK後にPのRUNNINGを待つ順序は循環するため禁止します。wire ACKの保存完了と、
通常startへの成功応答・artifact参照解放は別の責務です。private側と通常側で二重completeしません。

ACK保存後に通常readyが失敗/不明になっても、保存ACKをUNKNOWNへ格下げしません。
元startは結果不明として原本/予約を保持し、門を開かず、同じ起動を再作用しません。
同じ認証済みM/session・元BOUND原bytesのACK読戻しは、元startを完成/再OPEN/再解放しません。
旧nonce/世代/P起動/別原要求や新operationIdへの読替えを拒否します。
初回のCLI応答喪失も新IDの起動へ切り替えず、元operationの保存状態を確認します。

制御受送信は実際の管理startから使うinstance限定の有界進行へ結束します。
共有4workerが待機中でもHELLO/BOUND/同BOUND読戻しが進み、DB transaction/instance lock内で待ちません。
同instanceの未終端/不明slot・native資源・所有Mを新runへ再利用せず、ownerが保持します。
供給providerやlaneだけを先に追加する成果にはしません。

### 依存と確認範囲

旧固定Mod `4828499eb05ff2b168f82705ab842e92e751adf1`は、通常world入口の
`WorldRunBootstrap.prepare`で管理run本人bindingを未完了として拒否します。
旧5propertyのManagedRunOptionsや非管理WorldRunGate/NormalWorldSavesを、Mのwire2実peerと扱いません。
固定Data `e5719b310da191abd6aa94c534dbb1d37f35c62d`の管理run APIだけでも、Modの接続完了にはなりません。

現在の通常接続の前提はMod `1b36b6e29a86244f1d2c67dda9709bf9bc0cf26d`です。
旧登録依存のまま新Pだけをビルドして対応済みとせず、対応ModとPを同じ新固定bundleへ含めます。

実施順は、この共有合意の確定commit → Mod#597のM実peer/通常startupの確定commit →
.github#64の通常P接続とOS別受入です。Modはこの仕様と既wire/Profile/Data契約を参照し、
.githubのP helperへ実行依存しません。.githubに製品Mpeerを模倣実装しません。
P内の承認入力媒体をMod実装の待ち条件にせず、同時に実P-M接続をP側mockの成功から推定しません。

後続の反証は、承認/root/SID/hash不一致の作用前拒否、exact入力と所有Mの相関、
ACK前/後・ready失敗/commit返答不明・同BOUND読戻し・元start再要求、
二重complete/参照二重解放0、4worker飢餓と未終端slot拒否の交差を対象とします。
この文書の合意は実装/実P-M/Profile採用・両OS受入の成功ではなく、停止全保存/exitの証明でもありません。

### STOP_BLOCKの終了通知

正規に閉じたLOGICALは接続終了を照合し、Completion.writersの物理的な死亡必須集合へ含めません。DATABASE_PROXYは元proxy/childの実終了証明が必要です。元open/close・資源種別・未完了操作の履歴を削除して空集合にしません。

制御sessionのdoneは成功または確定失敗の終端通知です。内側失敗は元要求・応答、RECOVERY_REQUIRED、不明I/Oを保全してerrorと通知を公開し、元stopは既存CONTROL_UNKNOWNを返します。保全失敗時にも通知し、preservationErrorと未確定資源を保持します。通知だけで保存成功とはせず、確定済みstopの成功を遅れた例外で覆しません。通知のない期限切れは従来のSTOP_TIMEOUTです。各期限値とwireは変更しません。
