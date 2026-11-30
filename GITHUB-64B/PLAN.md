# .github #64 案B 実装計画

## 基準・境界

- task: `db-github-64`、branch: `feature/issue-64`。引継ぎ済みの担当worktreeだけを使用する。
- 引継ぎ済み開発基準: `82f2dca9d82f0ef9d11e0fe25bc5525874abd437`（`origin/main`と一致、開始時clean）。同じ確認のfetchは繰り返さない。旧追跡先`origin/feature/issue-64`との差分は今回のpush許可を意味しない。
- 正本: `SH/M23/github-64-redesign/DECISION.md`・`REDESIGN.md`・`CONTRACT-PLANB.md`と、[2026-11-26設計変更コメント](https://github.com/SushiEricWorkspace/.github/issues/64)。旧スライスの条件は継承しない。
- 前提: DataModel/Host 0.4.0（DataModel `aa0a3b7ed4221eae79c82acde15db536620548ca`）、Core 0.2.0（`9cbb7aaba545722d01fd5adae8d8eb2a50fa5f65`）、Mod `2335dc115cdee834a287bf8b6663ff29bdfda14d`、.github #148のmerge成果。
- #54所有の`postgresql_restore*`・snapshot採取/復元媒体・新moduleは編集しない。共有fileの変更が必要になったら、この計画へ対象と理由を記載して実装を止め、調整事項を返す。
- 各スライスは実装・必須検証・重点確認・公開文面を揃え、1論理commitにする。push/PR作成は行わず、スライスごとにレビュー待ちで止める。

## 完成条件の対応

Issueの8項目を以下のC1〜C8として追跡する。各スライスの局所成功をIssue全体の完成と扱わない。

| 条件 | 完成する挙動 | 担当スライス |
|---|---|---|
| C1 | 同じHで保存・再読込・連続保存・改名。H idleを含む通常/管理M・別Hの競合 | S2、S3、S4 |
| C2 | 価格だけの保存で在庫を戻さず、元ID/hash・expectedRevision・古い応答拒否を維持 | S2、S4 |
| C3 | DB/file片側成功・COMMIT応答喪失をUNKNOWNで保全。同IDのread-only照合・保存待ちbackup維持 | S2、S4 |
| C4 | idle切断・P/正常OS再起動の再照合。live H/M・旧backend・dirty/矛盾を誤解除しない | S3、S4 |
| C5 | cleanup失敗だけの恒久封鎖を廃止。所有process以外を停止しない | S3、S4 |
| C6 | 正常snapshotから新DB/新generation復元・新run・値照合。中断/容量不足/破損時は両側保全 | S5（#54確定後） |
| C7 | 実Manager/P/Hと既存#242/#243・Mod#597を両OSで受入 | S4、S5 |
| C8 | Python 3.12/JDK21の関連・全suite、共有契約の重点反証、旧専用コード/テスト/文書整理 | 各スライス、S4、S5 |

## 実装単位

### S1: 固定PG Host Hの起動入口

既存PG bundleから正式`PostgresWriterCli`を選ぶ限定起動入口を追加する。JDK・Host全依存・OS/architecture・class集合を固定bundleと照合し、旧SQLite/旧C/W/汎用Hostへfallbackしない。要求/秘密をargvに含めず、承認済み設定fileの指定だけを受ける。公開read-only lookupは同じ固定Hostを使用する後続接続先として確認する。

対象は新規`postgresql_writer.py`、専用試験とガイド。既存の`verify_bundle`/`verify_host_adapter`/classpath構築と正式Host stdio codecを再利用する。`database_adapter.py`の既存公開入口は変更しない。新Java helper・依存・IPC・schemaは作らない。S1はHの起動選択を完成させる単位であり、実sessionやManager結合の受入ではない。

### S2: Pの単一H sessionと型付き編集

Manager writer sessionごとに単一Hを保持し、Open→Read/Editの直列処理→Closeへ接続する。lease/epoch/generation・固定settings/hash・元ID/hashをPで結び、DB/file/journalの判定はHostへ委ねる。結果不明後はEditを再送せず公開lookupへ接続する。要求本文・秘密をRegistry/argvへ記録しない。既存Running proxyのtyped仲介は維持する。

対象候補は`writer_control.py`、限定H session module、`registry.py`のdispatch、`runtime_process.py`の必要最小限。共有APIは確定Data DTOを使い、Manager側変更が必要なら契約差分を先に報告する。

### S3: 共通start・切断・P再起動と資源管理

通常/管理startを同じworld lock・PG正常記録へ接続し、旧Ready/CLOSED packet依存を外す。P再起動時は対象ごとの実排他・DB/run・元結果で再照合する。新受付遮断→drain/照合→DB/session close→H終了とし、Job/groupは所有対象に限定する。cleanupとデータ結果を分離し、live writer/旧transaction不明を解除しない。

対象候補は`runtime_control.py`・`registry.py`・H session・`runtime_process.py`。#54の媒体は変更しない。

### S4: 両OSの実P/H・Manager受入と旧機構の除去

S2/S3を通したC1〜C5/C7の実受入、正常再起動/旧backend/部分保存/応答喪失の反証を実施する。正常OS再起動・GUIに介入が必要な確認は別途許可を求め、未実施として区別する。

新経路の受入後、`offline_control.py`のC/W状態機械、`offline_process.py`の操作別W/Ready/exit専用入口、`offline_controller_bundle.py`・`OfflineControllerMain`と専用試験・ガイド、`runtime_control.py`の旧offline wrapper/guardを除去・置換する。`database_proxy_pipe.py`のpinと段階recoverもRunning proxyの呼出し元を確認して除去する。frame上限・送受信・共通process/ports・start/stop/Running proxyは保持する。旧遷移だけのテストは除去し、保存/排他/保全の観点は新経路へ移す。旧保存資産・旧bundle・`build/`生成物を削除しない。

### S5: #54確定媒体による異常snapshot復旧と最終接続確認

#54の確定commit/APIを受け取ってから着手する。異常元を保持し、検証snapshot→RESTORE_EMPTY新DB→schema/元identity/内容・ACL→新generation adopt→最後にactive切替→Manager再接続へ接続する。媒体処理を#64で再実装しない。C6とC7の復元後接続、C8の残りを完了する。#54未確定中は未着手とする。

## 検証・成果物

- Python 3.12、`PYTHONUTF8=1`、JDK21。関連試験と全suiteを実行し、実行/skip/未実行を分ける。通常start fixtureの期限・期待値は緩めない。
- Windowsの資源gateはGradle 16GiB、PG/server 24GiB、unittest 8GiB、C:空き100GiB以上を丸め前の値で比較。Macは6GiB/30GiB。資源不足は待機理由として記録し、管理外process・WSL・共有PGを停止しない。
- 実機は専用fixture/port。26335/36・26345/46・26350/51・25770〜79は禁止。Macは登録済みSSH・絶対作業場所・転送hash確認。primary、Mac Git refs、Homebrew、共有Gradle cacheを変更しない。
- スライスごとに`RESULT-S<n>.md`と`S<n>/commit-message.txt`・`pr-title.txt`・`pr-body.md`を保存する。公開用文面にOSユーザー名・ローカルpath・attributionを含めない。部分成果のPR文面は`Refs #64`とし、全体完成までcloseを示さない。
- 共有契約/依存先の変更判断、新規・変更ドメイン知識は根拠とともに結果へ返す。実装方針をAI-Knowledgeへ記録しない。

## 進捗

- 計画作成、設計正本・Issue改訂コメント・固定Host公開API確認済み。
- S1: 固定起動入口・専用試験7件・ガイドを実装。専用試験、全suite（3,451件、失敗/error 0、skip 12）、正式Host起動負例が成功。1論理ローカルcommitの対象としてレビュー待ち。結果と公開用文面は`RESULT-S1.md`・`S1/`参照。
- S2〜S4: 未着手。S5: #54確定待ち。
