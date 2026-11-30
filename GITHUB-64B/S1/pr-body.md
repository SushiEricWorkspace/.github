## 概要

- 案Bの単一Hを正式PG Hostへ限定し、旧C/Wや汎用Hostへのfallbackを防ぐ起動入口を追加した。
- #64全体の完成条件と旧機構除去範囲を5スライスに整理した。S1は起動選択までであり、Pのsession管理・Manager結合は後続で行う。

## 変更内容

- 既存の全bundle・Host検証とclasspath構築を再利用し、固定JDK/Hostと承認済み設定fileだけを選択する。
- 旧bundle、改変されたHost/JDK、別OS・architecture、外部classpath、相対設定pathの拒否を検証した。
- 設定承認・子環境・Job/group・stdio/session寿命の呼出元責務と未接続範囲をガイドに記載した。
- 優先度は`priority: low`、種別は`type: feature`。開発環境の補助機能で、通常のMod/Manager開発を止める前提にしないため。

## 検証

- [x] Python 3.12 / PYTHONUTF8=1の専用試験7件
- [x] 正式Host 0.4.0 / JDK 21.0.12.1の起動確認。不正設定を構造化REJECTED・終了値2で拒否し、stderrが空であることを確認
- [x] 全suite 3,451件（実行成功3,439、failure/error 0、skip 12、終了値0）。専用7件は内数
- [x] `git diff --check`と担当内の変更範囲・失敗時境界の確認
- ビルド: 新Java helper・依存追加なし。JDK21の既存proxy compile/vectorと旧C/WのJava回帰6件も全suiteで成功。
- skipはWindows対象外のOS依存11件と、入力未指定の条件付き実Gradle発行試験1件。skipを成功扱いしていない。
- 実PG編集、Manager/P/H結合、Mac受入、正常OS再起動、snapshot復旧はS2以降の対象であり、S1の成功に含めない。

## 関連Issue

Refs #64
