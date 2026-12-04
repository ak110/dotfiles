# `CI記録`だけを基準とする実行レビューの起動

計画がなく、CI失敗の修正だけを独立コンテキストレビューへ渡す場合の入力である。
exec-reviewの「起動」と、process-wiのCI修正の「修正系列」手順4を使う。

1. `レビュー基準: CI記録`と、CI記録の7項目（`agent-toolkit:process-wi/references/process-wi-ci-fix.md`「修正commitが必要なCI失敗を修正するエージェント」の手順3）、`修正系列の開始時のHEAD`、`原因commitOID`を渡す。
   CI記録には、原因commitを作った担当がその時点で持っていた情報を直接書く。
2. `review_contract`の保存先を渡す。
   単一条項は既存書式で直接渡せる。
3. 指摘管理表は`agent-toolkit:exec-review/references/review-record-table.md`「レビュー指摘管理表のパス」の`CI記録`の行に従い、同じ修正系列では同じ表を引き継ぐ。
   この表を使い、各修正の初回レビューもexec-reviewの「ラウンド番号の保持先」で`round`を決める。

`CI記録`だけによる起動は、`レーン識別子`や`<レーン識別子>-exec-review`の命名の対象外とする。
