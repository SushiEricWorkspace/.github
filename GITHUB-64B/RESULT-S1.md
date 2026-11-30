# S1: 固定PG Host Hの起動入口

## 状態

S1の実装・専用試験・全suite・正式Hostの起動負例・担当内差分確認は完了。1論理ローカルcommitの対象としてレビュー待ち。push/PR/merge/Issue closeなし。S2以降は未着手であり、#64全体は未完了。

## 変更

- `postgresql_writer.writer_command`を追加。既存の全bundle/Host検証とclasspath構築を再利用し、正式PG bundleの固定JDK・Host・OS/architectureと承認済み設定fileだけを選ぶ。
- 旧SQLite bundle・C/W・汎用Hostへのfallback、任意main/classpath/SQL/secret本文の受入口は追加していない。Pの設定承認・環境制限・Job/group・stdio/session寿命の責務をガイドへ明記した。
- `PLAN.md`へIssueの8完成条件・5スライス・旧C/W/pin/recoverの選択的除去範囲・#54との境界を記載した。
- #54所有fileと既存製品module、既存fixtureの期限・期待値、依存checkoutは変更していない。

## 検証

- Python 3.12、`PYTHONUTF8=1`。専用試験7件成功、失敗/error/skipなし（13.550秒）。固定配布の外部source/cache非依存、旧版・改変Host/JDK・別OS/architecture・外部classpath・相対設定・classpath区切り文字混入の拒否を確認。
- 正式Host 0.4.0 / JDK 21.0.12.1の実起動負例成功。不正設定を長さ付きJSONの`REJECTED`・終了値2で拒否。stderrは空、追加結果fieldはnull。PG/server・専用portは使用していない。子JVMは終了済み。
- 実起動に使用した既存bundle: `7396edfb1bfc471fd04a583a7d259d912d0ba870da48602df91effe7047ed914`。Mod `2335dc115cdee834a287bf8b6663ff29bdfda14d`、DataModel `aa0a3b7ed4221eae79c82acde15db536620548ca`、Core `9cbb7aaba545722d01fd5adae8d8eb2a50fa5f65`。正式DataModel JAR SHA-256: `34bc692bce82cb9c8a0fcc53206ce6c0e90c03749eb7f56e315cbe0eb7495abb`。既存bundleを読み取り再利用し、新しい#64入りbundleのbuild成功とは扱わない。
- 最初に参照した#148の途中bundleはMod固定commit不一致で作用前拒否。既存成果のmanifestを確認し、指定commitを含むbundleへ試験入力を修正した。製品の検証条件やmanifestを書き換えていない。
- 全suite: 3,451件、実行成功3,439件、failure/error 0、skip 12、終了値0（17,877.297秒）。専用7件はこの内数であり合算しない。JDK21のimport lock、既存proxyのcompile/vector 1件、旧C/Wのcompile/vector・fake lifecycle 6件も成功。旧互換試験の成功をPG実編集の受入へ転記しない。
- skip 12件はWindows対象外のOS依存11件（POSIX親classpath 1、Unix権限/umask 3、Darwin FILE API 3、PG実行bit 2、macOS Unix socket 1、FIFO 1）と、入力未指定の条件付き実Gradle発行試験1件。新Java source・依存・Gradle処理の変更はなく、S1に新規buildは発生しない。skipを成功件数に含めない。
- 全suite開始前資源: RAM空き33.705570220947266GiB、C:空き215.15263748168945GiB。8GiB/100GiBを丸め前に比較して通過。
- `git diff --check`成功。担当内重点確認では、起動選択がadmissionを代行しないこと、外部classpath・別版・別OSの拒否、argvへ要求/秘密本文を入れないこと、既存入口と#54へ変更を混在させていないことを確認した。

記録は共通commandsログと、Git対象外の`build/GITHUB-64B/`へ保存。

| 内容 | コマンド記録ID |
|---|---|
| 専用試験7件 | `20261130T143834Z-1736865efe2b4328a320746e673e2f7c` |
| 全suite | `20261130T144022Z-c686159aa7164b81b19364cc3b506391` |
| 途中bundle拒否 | `20261130T144211Z-b03e5caa8436440984da609585c24a5f` |
| 正式Host起動負例 | `20261130T144422Z-eacb79b5ce354cf684d5ed360feec74c` |

記録用Pythonのsandboxアクセス拒否は、指定どおり同じ記録付きコマンドを権限審査へ渡して実行した。未記録でのコマンド実行なし。再委譲なし。

## 残り

- S1の実装・検証・公開用文面は完了。ローカルcommitはこのスライスだけを対象とし、pushせずレビュー待ちで止める。文面は`S1/commit-message.txt`・`pr-title.txt`・`pr-body.md`。
- S2: PのH session保持・型付き連続編集・同ID照合。
- S3: 共通start・P再起動・切断/cleanup分離。
- S4: 実Manager/P/H、両OS・異常系受入、旧C/W/pin/recoverの除去。
- S5: #54確定媒体待ち。異常snapshot復旧の接続は未着手。

実PG編集・正常admission・Manager結合・Mac・正常OS再起動・snapshot復旧は本S1の実行範囲外。新規・変更の業務ドメイン知識はない。

全suiteの実行ID`36199`は終了値0で終了。正式Host起動負例の実行ID`80328`も検証成功で終了し、子JVMの終了値2を確認した。継続が必要な自己起動バックグラウンドタスクはない。
