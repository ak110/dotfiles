# 公開範囲の記録形式

`termination-evidence --decision-file`に渡す公開範囲のJSONのフィールド。

| フィールド | 値 |
| --- | --- |
| `session_id`、`input_id` | `termination-evidence --context`が返す元の入力の識別子 |
| `action` | `publish-scope` |
| `scope` | `既存の判断基準どおり`、`push・CIまで`、`commitまで`、`commitしない` |
| `origin` | 依頼文の指定は`instruction`、ユーザーの回答は`answer`、恒常的な承認は`standing-authorization` |
| `reason` | 判断理由 |
| `policy_file` | 恒常的な承認の根拠となるエージェント向け文書の絶対パス |
| `work_id` | 既存の作業の識別子 |
