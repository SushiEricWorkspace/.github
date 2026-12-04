# 案Bの単一Host H

停止中PG worldの編集は、Manager writer sessionごとの単一H本人が正式DataModel/Host 0.5.0の`PostgresWriterCli`を使う。操作別W・owner専用C・終了観測専用子は作らない。

`postgresql_writer.writer_command(bundle, settings)`は、全bundleとHost ZIP/POM・展開JAR・Mod固定DataModelとの一致を既存検証で確認し、同じOS/architectureの固定JDK/Host classpathと`--settings`だけを返す。旧bundleや旧C/W/汎用Hostへのfallbackはない。設定fileの内容を読んだり、Hを起動したり、worldの起動許可を与えたりはしない。

Pは運用者登録から設定のACL・原文hash・binding・接続先・secret分離を承認し、固定した設定fileの絶対pathを渡す。Manager要求から設定path/classpath/SQL/secretを選ばせない。本文はHost既存codecの4byte長付きstdio frameで送り、argvとRegistryへ保存しない。子環境の制限、起動前のJob/group所属、lease/epoch/generation、元要求、期限とsession寿命はP側接続の責務である。

HostはOpenでOS world lockを取り、idleを含めClose/EOFまで保持する。同じHへRead/Editを直列に渡し、SAVEDはDBと既存journal/fileの完成結果として扱う。各Edit後のJVM exitを要求しない。UNKNOWNや応答喪失後はEditを再送せず、元ID/hashの公開read-only lookupで照合する。CLOSED/exit0だけで保存成功やsnapshot適格を認定しない。

停止中のP接続は既存`writer-open/io/check/close`に`writerMode=offline-pg`、整数`storageContractVersion=2`、UUIDの`sessionId`と既存TOKENを指定する。Mの`runId/nonce/managementEndpoint`は指定しない。`writer-open`は`intent=edit`で一つのHを生成し、`intent=lookup`では`originalOperationId`で指定した元Editの照合だけを接続する。通常RUNNING接続のmode省略・監視socketとは分岐する。

Pはgenerationに固定された既存game設定・秘密slotを再利用する。H用予約→元DBのCONNECT解放→正式H起動→本人終端/lock拒否確認→閉門の順とし、追加roleやHost改版を要求しない。lock取得前/解放後の開門窓にはP外の通常ゲーム入口が先取りできる。この場合はH Openを拒否して閉門し、元証拠を保全する。既存PG接続をREVOKEで停止したとは認定しない。

`writer-io.request.action=host`には`kind=read/edit`、正式HostAdapterRequestの生UTF-8を保全した`requestJson`、直前の`expectedRunSha256/expectedStateRevision`を指定する。外側operationIdは内側requestIdと同じUUID。Readは保存点不変、SAVEDはrevision増加を検査し、応答は`hostResponseJson/hostResponseSha256`で返す。同ID再提示は最新保持応答の再読込だけで、Hへ再送しない。本文は最大56KiB、escape後の公開envelope全体は64KiB、正式Host frameは1MiBまで。

保存不明時は新規操作を止め、`action=host-lookup`、元`originalOperationId`、同じ`requestJson`を提示する。Pは元本文hashを照合し、元H終端・閉門後に固定lookup CLIを同じ先開け方式で実行する。元本文は変えず、lookup専用コピーだけdeadlineを解除して正式READ ONLY APIへ渡す。結果は`lookupResponseJson/lookupResponseSha256`。COMPLETEの元ID/正式業務hashはManagerでも照合する。NOT_FOUNDを再送許可にせず、COMPLETEだけでrunを正常化したり新規編集を再開したりしない。

timeoutSecondsはpayload直下の正整数。最大は編集open120秒、lookup attach30秒、Host操作30秒、lookup/close60秒、check5秒で、CLI/SSHは外側に5秒を加える。既存startの期限は変更しない。SQL結果不明は元予約・gate状態・要求hashを保持し、自動GRANTしない。再起動時は未閉門Hを先に再照合し、承認PG設定/元DB確認なしで新規受付を再開しない。

PG shopの汎用write/move/delete/directory操作はRUNNINGでも拒否する。停止中は非shop更新・Management APIも禁止し、OPEN編集接続に限ってcompat/configとitem/ore/recipeの限定bootstrap読取を許可する。shop_dataは名前のlistだけを追加で許可し、本文はHの型付きReadで取得する。lookup専用・UNKNOWN・CLOSING・CLOSEDからは元要求の照合/状態確認/本人closeだけを許す。H資源・CONNECT gate・元Edit結果は独立して記録する。

停止中の商品ID一覧は`writer-io`の`request: {"action":"list","path":"shop_data"}`で取得し、子directoryは`shop_data/weapons`のように`/`で指定する。解決先はactive generationの承認済みsettingsのshop rootに固定される。応答は`{"entries":[{"name":"weapons","isDirectory":true}]}`と同形で、子一覧には商品file名（`.yml`付き）も含む。各segmentが`a-z0-9_`、完全IDが256文字以下のdirectoryと、タブ配下の商品fileだけを返し、不正名・非yml・保護名・linkは除外する。rootの`list`（空path）にもshop_dataの存在情報を含む。shop_dataの`read`/`server-read`や書込みをこの入口へ送ることはできない。

P内部の承認済み設定は既存`RuntimeControl.configure_postgresql`でメモリへ登録し、同じRegistryを`supervise(..., registry=registry)`へ渡す。未完了Hが残る停止枠も登録できるが、この登録ではSQLや回収を実行しない。標準Supervisorがsingleton lockを取得し、起動記録を更新した後、IPC要求の受付前に元Hの終端と閉門を確認する。管理wireからbackendや秘密を登録する入口は設けない。再起動後の一般的なRegistry復旧待ちを、H閉門だけで正常状態へ変更しない。

`accept-postgresql-writer.py`は新規の専用PG fixtureと固定配布を使い、連続保存・価格変更時のstock不変・stock変更/移動・履歴/manifest・直接要求拒否・正式lookup・通常ゲームadmissionの別JVM競合を検証する。Minecraft server本体の起動、Manager実画面/結合、OS再起動、異常snapshot復旧の受入とは区別する。snapshot/復元媒体は本moduleで実装しない。
