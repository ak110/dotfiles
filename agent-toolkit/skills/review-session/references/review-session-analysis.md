# 準備結果の欄

守る結果: `session-review-prepare`が出力する保存物と超過・未確認欄の意味を一元参照できるようにする。

| 保存物 | 内容 |
| --- | --- |
| `bundle/comparison-materials.jsonl` | `record`・`line`・`result_line`を含む比較材料の全量 |
| `bundle/review-index.jsonl` | 全候補ID、必須性と`evidence_path` |
| `bundle/candidates.jsonl` | 候補の全項目と出所 |

`conversation_inline_over_budget_bytes`は発話全文と省略行だけを概要に仮置きした際の上限超過UTF-8バイト数、`unconfirmed_scope`は未解決記録と識別子未取得の呼び出しを示す。
