# PostgreSQL貸出の返却契約

既存releaseで未起動貸出とM正常停止済み貸出を返却する。独立承認PGが同じRegistryへ登録されていることが前提。SQLite・未登録PG・空枠の条件は変更しない。

## 許可する状態

| 現在貸出 | 条件 |
| --- | --- |
| M起動予約なし | 従来の未起動契約。READY、または既存完成世代を借りた直後のLEASED_STOPPED。取得監査・現在epochの起動予約不在を確認する |
| M起動歴あり（現在世代で停止） | LEASED_STOPPED、generation_bound、run_id、実runtime_proofが必要。既存の正常停止証跡・hash・process/group終端を照合する |
| M起動歴あり（旧世代から復元直後） | 完了済みPG restore/resetで新世代（RESTORE_EMPTY）へ交代した直後のREADY（run_idなし、generation_bound）。PG probeで正式保存点（phase.type != new_game）と、supersede済み旧世代runのBLOCKED・process/group終端を照合する |

起動歴があるNEW_GAME READYや一般READYは許可しない。全runの受付正本について、過去lease/epochまたは現在lease/epoch、世代、nonce、起動操作fingerprint、BLOCKEDを照合する。完了済みPG restore/reset journalで正式に世代交代（supersede）された旧世代の異常run（BLOCKEDとprocess/group終端は必須）・SUPERSEDEDな旧失敗start/stop・閉門終端済み旧Hは原本不変のまま保全通過させる。M/H/lookup/child・現在世代の未解決操作・動的予約が残れば返却しない。期限切れやUNKNOWNを自動回復しない。

## 永久DB予約と正式正常点

pg-databaseという名前だけで予約を許可しない。割当操作がCOMPLETEDで、元receipt・journal・容量承認hash・instance/lease/epoch・クラスタ/DB・完成世代とCOMMITTED journalが対応することを確認する。正当な旧世代の保護予約も保持し、現在profileで旧DBへ接続・正常化しない。この検証はreleaseに加えwriter-open/host-lookup・P再起動recoverでも共用し、複数世代の永久DB保護予約が共存する状態で新世代のH編集・復旧・返却を通す。

現在世代には固定Hostの正式PG probeを実行し、settings/binding/revision/catalog・閉門/排他を検証する。M正常停止後はgame_saved/offline_edited/maintenance_completeが必要で、new_gameをM正常保存点へ読み替えない。未起動のnew_game返却は引き続き可能で、H編集開始の許可とは異なる。

instance OS lockと既存H lock、最大30秒の照合期限、Registry transaction外の外部I/Oを維持する。確定transactionでTOKEN/期限、枠・資源snapshot・起動履歴を再検査する。返却はlease解除だけで、generation/artifact/DB/正常点/永久予約/停止証拠を変更・合成しない。

永久予約と完成証拠の寿命は[GC契約](gc-guide.md)に従う。#54媒体・DataModel/Host/Core/Modの形式や正式入力は変更しない。

## Managerからの要求と応答

Managerは自分のACTIVE lease/owner/epoch/現在generationを既存lease-checkで検査する。M起動済みなら本物の正常停止完了を確認し、Hがあれば新規保存を止め、受理済み結果を確定してwriter-closeの正常終了を確認する。同じTOKENでreleaseを送る。

envelopeはversion=1、command=release、operationId、dryRun。payloadはinstanceId/leaseId/epoch/expectedGenerationの4項目。backend/owner/proof/path等を追加せず、TOKENはprivate入力経路で渡す。

成功resultはinstanceId/released=true/epoch。同ID・同payloadのreplayとdryRunも従来どおり。Managerは成功した時だけ保持leaseを外す。ManagedLease.releaseの応答検査・RELEASED遷移はそのまま利用できる。

新codeはない。BUSYは未終端資源・操作中/不正な予約、RECOVERY_REQUIREDは未解決操作やPG正常点不一致、PROOF_REQUIRED/PROOF_MISMATCHやPROCESS_*は保存/本人/終端証拠不足を示す。正当な永久予約の存在だけではBUSYにしない。

失敗・応答喪失は既存UNKNOWN保全。同じ元要求の照合以外に、別ID自動再送、再acquire、予約削除、自動recover/adopt、Edit再実行を行わない。
