# 独立投入の入力仕様

| 項目 | 形式・意味 |
| --- | --- |
| `request_id` | 英数字で始まる英数字・`_`・`-`の128文字以内のID |
| `target_repo` | 正規化したリポジトリURL（`github.com/example/repository`の形式） |
| `source` | 起票経路の識別子。登録時もこの値を維持する |
| `origin` | `kind`が`human`または`agent`、`text`が逐語原文であるobject |
| `requirements` | 確定要件の非空文字列配列。1件以上 |
| `observations` | 観測した事象の文字列配列。観測なしは空配列 |
| `evidence` | 証拠本文を含む文字列配列。1件以上 |
| `update_targets` | 更新対象と保留の扱いを明記した文字列配列。新規だけの場合もその旨を1件以上記す |
