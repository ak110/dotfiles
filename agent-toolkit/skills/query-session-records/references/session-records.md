# セッション記録の形式と照会

ホスト別の記録形式と本文検索の例を示す。

## Claude Codeの記録

- Claude Codeのセッション記録はプロジェクト別のJSONL（親会話とsubagent会話）として保存される。
  `agents_server`経由のセッションは`atk agents logs <session_id>`または`atk run-script session-review-prepare -- --agents-session-id <session_id>`で解決できる。
- Codex・OpenCode・Antigravityの記録も同様に登録簿または各ホストの保存領域から解決する。

## 本文の検索

Codexの記録は`atk run-script session-review-evidence`の`--codex-thread-id`で照会する。
ファイルを探す時は`sessions`の日付階層と`archived_sessions`の直下の両方を見る。

```text
atk run-script session-review-evidence -- --transcript <記録の絶対パス> --grep '(?i)last-modified' --summary-only
```
