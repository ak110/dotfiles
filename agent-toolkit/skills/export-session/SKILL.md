---
name: export-session
description: >
  Claude Code・Codexの会話を読み返し・共有用のMarkdownとして保存する時に使う。
---

# セッション会話のエクスポート

## 目的

Claude CodeやCodexのセッション記録を、読み返しや共有に適したMarkdownファイルとして出力する。

## 主な手順

1. `atk agents logs --help`で対象指定や出力オプション（`--latest`・`--include-thinking`・`--include-subagents`・`--output-dir`等）を確認する。
2. `atk agents logs <対象> --format markdown`を実行して保存先パスを確認し、ユーザーへ出力先を伝える。

## 注意点

- 共有先が外部である場合は、出力Markdownに秘匿情報や個人パスが含まれていないか確認してから共有する。
