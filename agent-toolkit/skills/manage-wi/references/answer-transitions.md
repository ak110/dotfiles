# UWI回答のデータとCLIの仕様

## 回答の保存・終了

`source: github-submission`のUWIに「取り込む」と回答すると、atkは`github_source`が同じAWIを1件だけ残し、UWIを採用で終える。
「取り込まない」ではAWIを登録せず、UWIを不採用で終える。
どちらも回答の保存と同時に処理される。

`--answer-dispositions`は項目ごとの指定を状態変更前に確認し、既存の処理結果に記録する。
例: `{"20260401-100000-001.md":{"artifact":"docs/design.md「一覧の並び順」"},"20260401-100000-002.md":{"reason":"今回の試行に限る回答"}}`。

## 旧scope

`accepted_scopes`には先頭の`agent-toolkit:`を欠く旧形式（例: `process-wi single-lane`、`review-session batch`）も並ぶ。
下のうち1行目は通常、残りはbatchモードに当たる。

```text
agent-toolkit:session-review
agent-toolkit:session-review batch
agent-toolkit:session-review-batch
```
