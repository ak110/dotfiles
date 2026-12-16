# UWI回答のデータとCLIの仕様

## スレッド形式の判定と通知

必要なときは`agent-toolkit:manage-wi-records/references/answer-transitions.md`の同名の節を読む。

## 回答の保存・終了

必要なときは`agent-toolkit:manage-wi-records/references/answer-transitions.md`の同名の節を読む。

## 旧scope

`accepted_scopes`には先頭の`agent-toolkit:`を欠く旧形式（例: `process-wi single-lane`、`review-session batch`）も並ぶ。
下のうち1行目は通常、残りはbatchモードに当たる。

```text
agent-toolkit:session-review
agent-toolkit:session-review batch
agent-toolkit:session-review-batch
```
