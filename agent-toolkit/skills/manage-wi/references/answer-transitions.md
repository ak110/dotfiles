# UWI回答のデータとCLIの仕様

UWIのスレッド判定・通知・回答終了オプション・旧scope互換を示す（投稿操作は`agent-toolkit:draft-wi/references/draft-uwi.md`）。

## スレッド形式の判定と通知

- 直近のエージェントの問い（`report`の1件目を除く）の後にユーザー投稿がない状態を「回答待ち」、最後のエージェント投稿より後にユーザー投稿がある状態を「未処理投稿」と判定する。
- 承認として有効なのは直近の問いに対する最新ユーザー投稿だけであり、スレッド区切り行（`<!-- atk-uwi-`）の手動改変や2件目以降の全文編集は拒否される。
- `source: github-submission`のUWIは回答保存と同時に自動遷移し、通常UWIの終了時は`--answer-dispositions`で成果物反映先（`artifact`）または今回限りである理由（`reason`）を記録する。

## 旧scope

`accepted_scopes`は`agent-toolkit:`接頭辞なしの旧形式や旧名（`agent-toolkit:session-review`・`agent-toolkit:session-review batch`・`agent-toolkit:session-review-batch`）も互換受理する。
