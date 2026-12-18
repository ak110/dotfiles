# 公開範囲の記録形式

`termination-evidence --decision-file`に渡す公開範囲JSONのフィールド仕様である。

| フィールド | 値 |
| --- | --- |
| `session_id`、`input_id` | `termination-evidence --context`が返す元の入力の識別子 |
| `action` | `publish-scope` |
| `scope` | `既存の判断基準どおり`、`push・CIまで`、`commitまで`、`commitしない` |
| `origin` | 依頼文指定は`instruction`、回答は`answer`、恒常的承認は`standing-authorization` |
| `reason` | 判断理由 |
| `policy_file` | 恒常的承認の根拠となるエージェント向け文書の絶対パス |
| `work_id` | 既存の作業の識別子 |
