# 準備結果の文書と欄

| 保存物 | 内容 |
| --- | --- |
| `conversation.md` | 会話の流れ。UTF-8で100,000バイト以内 |
| `conversation_utterances_path` | 概要に収まらない時の発話全文 |
| `comparison-materials.md` | 委譲入力・規範読込の区分別の全件、表示、省略件数 |
| `bundle/comparison-materials.jsonl` | `record`・`line`・`result_line`を含む比較材料の全量 |
| `bundle/review-index.jsonl` | 全候補ID、必須性と`evidence_path` |
| `bundle/candidates.jsonl` | 候補の全項目と出所 |

`conversation_inline_over_budget_bytes`は、発話全文と省略行だけを概要に仮置きした場合に上限を超えるUTF-8バイト数である。
`unconfirmed_scope`は未解決の記録と、識別子の取れなかった呼び出しを示す。
