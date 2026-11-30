# 案Bの単一Host H

停止中PG worldの編集は、Manager writer sessionごとの単一H本人が正式DataModel/Host 0.4.0の`PostgresWriterCli`を使う。操作別W・owner専用C・終了観測専用子は作らない。

`postgresql_writer.writer_command(bundle, settings)`は、全bundleとHost ZIP/POM・展開JAR・Mod固定DataModelとの一致を既存検証で確認し、同じOS/architectureの固定JDK/Host classpathと`--settings`だけを返す。旧bundleや旧C/W/汎用Hostへのfallbackはない。設定fileの内容を読んだり、Hを起動したり、worldの起動許可を与えたりはしない。

Pは運用者登録から設定のACL・原文hash・binding・接続先・secret分離を承認し、固定した設定fileの絶対pathを渡す。Manager要求から設定path/classpath/SQL/secretを選ばせない。本文はHost既存codecの4byte長付きstdio frameで送り、argvとRegistryへ保存しない。子環境の制限、起動前のJob/group所属、lease/epoch/generation、元要求、期限とsession寿命はP側接続の責務である。

HostはOpenでOS world lockを取り、idleを含めClose/EOFまで保持する。同じHへRead/Editを直列に渡し、SAVEDはDBと既存journal/fileの完成結果として扱う。各Edit後のJVM exitを要求しない。UNKNOWNや応答喪失後はEditを再送せず、元ID/hashの公開read-only lookupで照合する。CLOSED/exit0だけで保存成功やsnapshot適格を認定しない。

S1で実装したのは固定起動選択だけである。Pのsession管理、実編集・start競合、Manager実結合、切断/再起動の再照合、旧C/W・pin・recoverの除去、両OS受入は後続スライスで行う。異常snapshot復旧は#54の確定媒体へ接続し、本moduleで媒体を実装しない。[実装計画](../../GITHUB-64B/PLAN.md)を参照する。
