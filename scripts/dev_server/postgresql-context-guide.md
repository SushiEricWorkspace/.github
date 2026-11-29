# PG参照・承認profileと秘密slot（S2）

正本は.github#148の2026-11-26案Bコメント、#147のDESIGN §11〜14、固定DataModel 0.4.0とMod `667d858c4f4388156daf042421a2f4f7a1033db1`。運用port、deployment、DB/role名、secret/passfile配置、TLSは必須の独立入力とし、fixtureの値を既定値へ転用しない。

## 非秘密参照

`postgresql_context.approve_context`はMod descriptor v2（storageContractVersion=2）の`database`を、Dataの`PostgresRunBinding`の9項目と一致させる。connectionReference、deploymentUuid、databaseUuid、worldUuid、generation、worldRoot/worldIdentity、ownershipDirectory/ownershipIdentityを保持する。world/generationはdescriptorと一致し、所有境界はworld・instances・snapshots配下へ置けない。

generationを切り替える呼出元は`require_same_world(previous, current)`を使い、同worldのUUID・所有directory・実測identityを維持する。新DB/generationになっても所有境界を取り直さない。実体identityの取得、Dataのadmission、M/H/maintenance本人によるOS lock取得はS3/S4/#64の責務であり、文字列の照合成功で代用しない。Registry sqlite3と既存generation記録はS2では変更しない。

settingsはDataの公開`PostgresOfflineLookupSettings` format 1をそのまま読む。descriptorの`postgresSettingsSha256`は元UTF-8 bytesへ一致させる。bindingとconnectionは要求から作らず、運用者の固定登録から独立に渡す。shop、割当operation/request、容量確認hashを保持するが、receiptの実在・容量の有効性はS3で検証する。秘密本文はDTO、bundle、Registryへ入れない。

## exact profileと固定Mod vector

`validate_managed_launch`は旧v1に加え、固定Modのprofile v2/storageContractVersion=2を受け付ける。v2は既存slotに`postgresSettings`を追加し、`-Dsushieric.postgresql.settings=${postgresSettings}`を必須とする。`org.sqlite.*`は拒否する。既存のtoken制限、完全一致、JNA/privateTmp/java.io.tmpdir、attach禁止は維持する。

PGの`freeze --managed-profile PROFILE`はv2だけを`launch/managed-postgresql-candidate.json`へ保存する。候補は実exportのclasspath・JVM引数・DLI/remapに一致する必要がある。候補なしのfreezeも可能。旧runtimeへv2、PGへv1、旧候補の混入は拒否する。候補収録は承認や起動許可ではない。

固定Modの`mod-control-vectors-v3-pg.json`を原文で収録し、LF原本SHA-256 `07a46b5c84a8003d4c191e08b9a0ad45f7d57f640922cf0cafd11d06281e4faf`で照合する。Windows/Darwinのdescriptor/settings/profileとPRE/GRANTを消費する。PGはwire3、nativeSourcesはJNAのみ。旧GRANT/wire2承認を流用しない。起動後BOUND/SAVEのPG Data相関はS4まで明示拒否する。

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

Windows nativeではACL・親directory・hardlink・保持中の書込み/rename拒否を検証する。macOSのowner/mode/拡張ACL分岐はWindows上のfakeで検証し、macOS実fd/ACL・実認証・実P/Mは未検証として残す。fakeの認証失敗例外は保持資源の解放だけを確認し、実PG認証成功/失敗の代用にしない。
