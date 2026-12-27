---
name: query-session-records
user-invocable: false
description: >
  Claude Code・Codex・OpenCode・Antigravityのセッション記録の所在と形式を調べる時、
  `session-review-evidence`などで記録の本文を照会する時、トークン・所要時間・費用・初回品質を集計して判断の根拠にする時に使う。
---

# セッション記録の照会と集計

## 目的

必要な範囲だけを安全に照会し、記録を根拠に分析・集計する。

## 本文の検索

このホストのClaude CodeとCodexの全会話（保管済みを含む）からユーザーの発話と確認への回答を探す時は、次を使う。
初回は記録を読み、発話の原文と出所を状態ディレクトリの`session-review/user-events.json`に保存するため、記録が多いと数分以上かかる。
次からは変更分を読み直す。
委譲先や非対話実行（Claude CodeのSDK、`codex exec`）に渡った指示は除き、そこでの確認への回答は残す。
一致がない時は`summary`の`scan_roots`と`unresolved-record`で検索範囲と欠落を確かめる。

```sh
atk run-script session-review-evidence -- --scan-all --user-events --user-match-fixed '<語句>'
```

セッションIDか`agents_server`登録簿から記録を特定し、`atk run-script session-review-evidence`か`atk agents logs`で調べる。
よく使う照会は次の5つで、Codexの記録は`--claude-session-id`を`--codex-thread-id`に替える。

```sh
atk run-script session-review-evidence -- --claude-session-id <ID> --user-events
atk run-script session-review-evidence -- --claude-session-id <ID> --grep '<正規表現>'
atk run-script session-review-evidence -- --claude-session-id <ID> --detail <記録>:<開始行>-<終了行>
atk run-script session-review-evidence -- --claude-session-id <ID> --detail <記録>:<行番号>
atk run-script session-review-evidence -- --claude-session-id <ID> --stats --summary-only
```

会話を通して読む時は、行の範囲を渡す。
その間の発話・本文・ツールの入力と結果の抜粋が、行番号と時刻付きで返るので、記録を読むコードを自分で書かない。
範囲の照会は、発話も結果も1件約1000字で切り、切った行に`omitted`の印を付ける。
原文で判断する時は、印のある行を`--detail <記録>:<行番号>`で読む。
`main`はメインの記録を指し、範囲の始点は`--grep`や`--user-events`が返す行番号から決める。

複数の会話から失敗した操作を探す時は、文言と期間で絞る。
全プロジェクトの会話から、結果に文言を含んで失敗したツール呼び出しが、記録のパスと行番号付きで返る。
Codexの記録は`--scan-codex-history ~/.codex`で探す。

```sh
atk run-script session-review-evidence -- --scan-claude-projects ~/.claude/projects --tool-calls --failure-fixed-string '<文言>' --since '<開始の時刻>' --observation-boundary '<終了の時刻>'
```

記録のファイルを直接指す時は`--transcript <絶対パス>`を使う。
Claude Codeの記録はプロジェクト別のJSONLで、親会話とsubagentの会話に分かれる。
Codexの記録のファイルを探す時は、`sessions`の日付階層と`archived_sessions`の直下の両方を見る。
担当のID（`a2-`で始まる）は`atk agents logs`に渡す。
交代の前の会話も含むため、`--since <時刻>`と`--until <時刻>`で範囲を絞る。
応答だけを読むなら`--responses`、操作と結果も読むなら`--verbose`を足す。

巨大なJSONLは全量表示や無制限の全文検索を避け、件数制限か要約を使い、全文が必要なら`保存先:`のファイルを部分読みする。

## 集計値の典拠

週次・期間の費用と効率は`atk run-script cost-metrics -- --since <開始日> --until <終了日>`で調べる（週はローカルの月曜0時起点）。
個別のトークンと所要時間は`atk run-script session-review-evidence -- --transcript <記録の絶対パス> --stats`で調べる。
実支払額とAPI単価換算の見積額は分ける。

### スキル起動の判定

一覧への掲載だけでは既読とせず、スキルや役割文書を読んだツール（`Skill`や定義ファイルへの`Read`）の成功記録で判定する。

### 初回品質とレビューの指標

初回実装でのレビュー合格率や手戻り回数を集計する時は、記録上で実際に完了した`atk wi`操作・レビュー結果・修正往復をセッションIDと記録行番号に紐付けて確かめ、特定できない属性は推測せず`unknown`として扱う。

## 暗号化された値

記録は直接書き換えない。
秘匿値・認証トークンや`encrypted_content`等の暗号化フィールドは復号・解析・転記しない。
