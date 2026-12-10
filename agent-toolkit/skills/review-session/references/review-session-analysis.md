# 準備結果の欄

| 保存物 | 内容 |
| --- | --- |
| `bundle/comparison-materials.jsonl` | `record`・`line`・`result_line`を含む比較材料の全量 |
| `bundle/review-index.jsonl` | 全候補ID、必須性と`evidence_path` |
| `bundle/candidates.jsonl` | 候補の全項目と出所 |

`conversation_inline_over_budget_bytes`は、発話全文と省略行だけを概要に仮置きした場合に上限を超えるUTF-8バイト数である。
`unconfirmed_scope`は未解決の記録と、識別子の取れなかった呼び出しを示す。
