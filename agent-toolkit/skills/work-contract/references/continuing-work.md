# 作業の引き継ぎと復元

追加入力の統合例と、全量bundleを作らずに会話を少量取得するコマンドを示す。

## 統合の例

- 推奨案への追加指摘: 元の利点と指摘を同じ要求集合へ統合し、維持・修正・別案を全体適合で比べる。
- 要件値の再訂正: 該当箇所を最新値へ置き換えて残工程へ戻り、要求全体の完成条件で検収する。
- 状況照会のみ: 要求集合を変えず、回答後に元の未完了工程を再開する。

## 会話の少量取得

```sh
atk run-script session-review-prepare -- --transcript <記録の絶対パス> --conversation-only --conversation-window --conversation-recent 30
```

対象記録は`--transcript`・`--codex-thread-id`・`--opencode-session-id`・`--agents-session-id`で指定し、圧縮後復元用の要約には`--conversation-digest`を使う。
期間や件数の抽出条件オプション（`--conversation-since`・`--conversation-after`・`--conversation-max-bytes`等）の詳細は`--help`を参照する。
