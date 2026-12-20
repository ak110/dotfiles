# セッション記録の形式と照会

ホスト別の記録形式と、本文検索・スキル起動判定・集計値の典拠を定める。

## Claude Codeの記録

- Claude Codeのセッション記録はプロジェクト別のJSONL（親会話とsubagent会話）として保存される。
  `agents_server`経由のセッションは`atk agents logs <session_id>`または`atk run-script session-review-prepare -- --agents-session-id <session_id>`で解決できる。
- Codex・OpenCode・Antigravityの記録も同様に登録簿または各ホストの保存領域から解決し、直接ファイルを書き換えない。

## 本文の検索

Codexの記録は`atk run-script session-review-evidence`の`--codex-thread-id`で照会する。
ファイルを探す時は`sessions`の日付階層と`archived_sessions`の直下の両方を見る。

```text
atk run-script session-review-evidence -- --transcript <記録の絶対パス> --grep '(?i)last-modified' --summary-only
```

- 全文が必要な時は`保存先:`に出力された一時ファイルを部分読取し、会話コンテキストへの大量流入を防ぐ。

## スキル起動の判定

- スキルや役割文書が実際に読まれたかは、ツール呼び出し（`Skill`や定義ファイルへの`Read`）の成功記録で判定し、システムプロンプト一覧への掲載だけをもって既読とみなさない。

## 集計値の典拠

- 週次や期間のコスト・効率集計は`atk run-script cost-metrics -- --since <開始日> --until <終了日>`（月曜0時起点のローカル週）を典拠とする。
  個別会話のトークン・時間内訳は`atk run-script session-review-evidence`の統計出力を典拠とする。

## 暗号化された値

- 記録に含まれる`encrypted_content`等の暗号化された値や認証トークンはそのまま扱い、解析や外部転記の対象にしない。
