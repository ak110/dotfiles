---
name: export-session
description: >
  Claude Code・Codexの会話を読み返し・共有用のMarkdownとして保存する時に使う。
---

# セッション記録のMarkdown出力

このスキルは、Claude Code・Codexの会話の記録を、ユーザーが読み返し共有できるMarkdownへ変換して保存する。

記録を取得でき、`atk`が使える場合は次の手順へ進む。
どちらかが使えなければ、ユーザーが提示した本文だけを整形し、その本文が出所であることを示す。

1. 出力の対象を識別する。
   現在の会話は、Claude Codeのメインでは、SessionStartの通知にある「この会話のセッションID」を使う（host-claude-codeの「自身の会話の記録」）。
   Claude Codeのメイン以外では環境変数`CLAUDE_CODE_SESSION_ID`、Codexでは`CODEX_THREAD_ID`を使う。
   ほかの会話は、次の`atk agents logs`へ渡すセッション識別子、`--project-dir`、`--all`のいずれかで指定する。
2. `atk agents logs <対象> --format markdown`で変換する。
   範囲と出力の指定（`--latest`、`--include-thinking`、`--include-subagents`、`--output-dir`など）は`atk agents logs --help`で選ぶ。
3. 見出しや説明文を書き足すときは`agent-basics:writing-standards`に従う。

返す報告に含める項目: 出力したファイルの絶対パス、対象のセッション、出力に含めなかった範囲。
