# 実行レビューの後任の入力

| 項目 | 形式 |
| --- | --- |
| `前回確認版` | 前回の開始時点とHEAD（Git管理外なら識別子と本文の複製）の記録ファイルの絶対パス |
| `引き継ぎ記録先` | 継続時の `（継続）` の表記はdelegateの委譲文と同じ |
| `rewrite_map` | `extra_params` のフィールド |

旧形式の表の読取・登録の例:

```sh
atk review-table show <前の表の絶対パス> --format=jsonl
atk review-table add <新しい表の絶対パス> --round <番号> --track exec-review --items-file <指摘原稿の絶対パス>
```
