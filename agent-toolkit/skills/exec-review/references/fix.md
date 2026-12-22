# 実行レビューの指摘とCI失敗の修正

レビュー指摘やCI失敗の採否を原要求と実害で判定し、対象worktree所有者が修正・検証・履歴整理を完了させる手順を示す。

## レビュー修正と指摘への採否・応答

1. `agent-basics:reviewee-standards/SKILL.md`を読んで従い、原要求の未達と通常利用での実害がある指摘を採用し、根拠のない過剰追加は不採用理由を残す。
2. 指摘管理表を使う場合は`atk review-table show`の`row-id`へ`atk review-table respond`で採否（`--decision-file`）と対応結果（`--response-file`等）を記録する。
   修正前の採否本文には`採否:`の行を1つだけ置き、値は`採用`・`不採用`・`移管`のいずれかだけとする。
   理由は別の行に書く（標準ラベルは`agent-toolkit:exec-review/references/review-record-response.md`）。
   移管は登録先を確かめ、対応不要理由に`移管先: <WIファイル名>`を1行添える。
   起動側は`show --round <対象回> --format=summary`の`unanswered_count`が0で、各`検収結果:`の短縮OIDが修正後のHEADと一致し、結果が合格なら再レビューへ進む。
3. 同一論点の反復指摘が起きた時は局所パッチを重ねず方式自体を見直し、レビュー担当が再レビュー「要」とした範囲は同一セッションへ`instruction: 再レビューせよ`で新`対象HEAD`を渡す。

## レビュー修正の履歴統合

- push前の自ブランチ上のレビュー修正は、`agent-toolkit:commit-changes`に従いamendまたはfixup＋autosquashで整理し新HEADで再検証する。
  共有ブランチやpush済み履歴で書き換え不可の場合は通常commitを追加する。

### 修正の完了報告

修正担当が委譲元へ返す時は`未commit差分なし`と新HEADの検証結果を確認し、`対応完了`（再レビュー不要条件を満たす場合のみ`対応完了（再レビュー不要）`、CI修正担当は`実装完了`）を先頭行にして検証根拠を返す。
