# モデル設定と工程の対応表

自由本文の委譲や期間配分で作業内容に合う`model_type`を選ぶ対応表を示す。

| `model_type` | 対応する工程 |
| --- | --- |
| `execute` | WI選定、計画、実装・修正、原因分析、結論の統合 |
| `chores` | 定型の追随作業、中規模の読取・要約・走査 |
| `chores_fast` | 定型走査、軽微な作業、コマンド実行 |
| `review` | 実行レビュー、UI/UXレビュー、WI原稿レビュー、読者別探索 |
| `review_fast` | 小規模・定型レビュー |
| `orchestrate` | オーケストレーターと`atk run-skill` |
| `write` | `agent-toolkit:delegate/SKILL.md`「日本語の起草と書き直し」の日本語の起草・改稿。対象外はユーザーが`write_models`のモデルの利用を指定したときだけ |
