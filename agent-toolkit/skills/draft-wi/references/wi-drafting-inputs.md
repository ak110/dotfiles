# 証拠取得のコマンド例

```sh
atk run-script session-review-evidence -- --delegation-record root --user-events
atk run-script session-review-evidence -- --claude-session-id <対象のセッションID> --user-events
atk run-script session-review-evidence -- --codex-thread-id <対象のthread ID> --user-events
atk run-script session-review-evidence -- --transcript <対象の記録の絶対パス> --user-events
atk run-script session-review-evidence -- --user-events-file <元の保存ファイルの絶対パス> --user-event-at <record>:<line>
```

```sh
atk run-script session-review-evidence -- --delegation-record parent --tool-calls --since '2026-11-29T12:30:00+09:00' --input-regex 'atk wi submit'
```
