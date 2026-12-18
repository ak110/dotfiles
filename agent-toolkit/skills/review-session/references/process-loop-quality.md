# process-loopの完了品質とユーザー負担の集計

守る結果: process-loopの完了不備・早すぎる終了・ユーザー発見不具合・不要確認を期間横断で一貫追跡し、次回batchが原資料を再読せずに比較できるようにする。

process-loopとの関係を確認できない事象や期間外の未観測を確定件数へ混ぜて指標が歪む害を防ぐため、それらは未確定または対象外として分離する。

## 準備と判定

1. 開始時刻と比較期間の開始時刻を時差付きで控え、`atk run-script process-loop-quality -- prepare --manifest <batchのmanifest> --since <初回の観測開始> --output <候補JSON>`を実行する。
   `bugfix`起動有無によらず候補索引・WI履歴・後日コメント・UWI回答を調べ、`previous_notes_revision`が`null`の初回は開始時刻より前を未観測とする。
2. 新着候補の根拠を開いて介入・確認分類を適用し、`bugfix`未起動と認可内残工程を残した未完終了を最終応答・原要求・認可・証拠から判定して未完残工程は処置または起票へつなぐ。
   完了WIの要求・検証・反映欠落は`incomplete-wi`、WI非紐付きの早期終了は`premature-turn`。
   途中経過発話・明示中断・必須入力待ち・認可外操作は不備から除き、通読で見つけた過去の未完終了や不要確認も根拠ID付きで加える。
3. 同一不良の再掲は同一事象IDへ束ね（回答後の再質問は別事象、改定時は初回判明時刻と元変更時刻を保持、自己発見・修正は加点せず別記録）、再実行での重複判定を防ぐため除外・未確定も全件記録する。

## 保存と比較

1. `atk run-script process-loop-quality -- record --prepared <候補JSON> --judgments <判定JSON> --output <managed-temp>/process-loop-quality.json`を実行する。
   - `observations`（0件でも1要素以上）には`id`・半開区間`since`/`until`・`channels`・`checkpoints`・準備JSONから逐語転記した`gaps`・`atk lane report`と`atk wi show`の双方で照合した通常WIの`adopted`を入れる。
     追跡不能は`null`、0件は空辞書。
   - `decisions`には全`candidates[].id`を漏れなく対応付ける。
     `id`・`at`・`observed_at`・`occurred_at`・`wi`・`evidence`・`references`（複数不良発話のみ`parts`）・`status`・確定時の`axes`を入れ、秘匿値漏洩と肥大化を防ぐため会話全文や秘匿値は写さない。
     `confirmed`/`excluded`/`unknown`。
     `incomplete-wi`・`premature-turn`・`user-defect`・`unnecessary-confirmation`・`self-detected`・`self-fixed`。
2. `summary --notes <private-notes> --since <開始> --until <終了>`（保存前比較のみ`--include <今回の判定結果>`）を前後両期間に実行する。
   発覚期・変更期の実数と採用期別の完了不備率（分母不明時は率を出さず、観測0件と未観測を区別）を報告へ載せる。
3. batch報告用UWI（通常報告には添付しない）の保存後に重複添付を避けて`atk wi attach <報告用UWI> <今回の判定結果>`を実行し、報告と添付の双方を確認してから`session-review-state -- finish`へ進む。
