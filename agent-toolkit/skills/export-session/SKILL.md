---
name: export-session
description: >
  Claude Code・Codexの会話を読み返し・共有用のMarkdownとして保存する時に使う。
---

# セッション記録のMarkdown出力

Claude Code・Codexのセッション記録を、ユーザーが読み返し・共有できるMarkdownファイルへ正確に変換して保存する（記録取得や`atk`利用ができない環境では提示本文だけを整形して出所を明記する）。

1. 対象セッションを特定する（現会話はClaude CodeメインがSessionStart通知のセッションID、他は`CLAUDE_CODE_SESSION_ID`または`CODEX_THREAD_ID`を使い、別会話はセッションID・`--project-dir`・`--all`で指定する）。
2. `atk agents logs --help`で範囲・出力オプション（`--latest`・`--include-thinking`・`--include-subagents`・`--output-dir`等）を確かめ、`atk agents logs <対象> --format markdown`で出力する。
3. 見出しや補足説明を追記する場合は`agent-basics:writing-standards`に従う。

返す報告に含める項目: 出力ファイルの絶対パス、対象セッション、出力から除外した範囲。
