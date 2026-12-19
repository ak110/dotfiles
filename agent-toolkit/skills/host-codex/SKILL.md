---
name: host-codex
user-invocable: false
description: >
  Codexで動いている時に使う。Codexの命令階層・ツール名の読み替え・権限と、共通の手順との違いを扱う。
---

# Codexホスト固有の扱い

## 目的

Codex環境でのプラグイン資源パス解決、ツール名の読み替え、二層待機、出力上限への対処を統一し、Claude Codeと共通の品質基準で作業を完遂する。

## 主な手順

### Codexホスト契約の適用

Codexで稼働しているセッション（メインおよび`agents_server`委譲先）では、共通スキルに加えて本書のパス解決とツール読み替えを適用する。

### Codexのplugin root解決

`agent-toolkit`の資源は配布済みの`agent-toolkit-codex`（または環境変数が指すplugin root）から解決し、`atk`コマンドを通じてスクリプトやWI操作を呼び出す。

### agent-basicsの資源解決

`agent-basics:<スキル名>/...`の参照は、Codex向けに同期・配置された`agent-basics`スキルディレクトリ上の対応する`SKILL.md`および`references/*.md`を読む。

### Claude Code向けに配置された規範の読込

リポジトリ内の`.claude/skills/`や`CLAUDE.md`に置かれたプロジェクト固有規範も、対象リポジトリで作業する際はCodexから同様に参照して遵守する。

### ツール名の読み替え

共通手順書にあるClaude Codeのツール名（`Read`・`Edit`・`Write`・`Grep`・`Glob`・`Bash`・`AskUserQuestion`）は、Codexが備える対応手段（ファイル読取・パッチ適用`apply_patch`・シェル実行`exec_command`・対話応答など）へ読み替えて実行する。

### agents_serverの二層待機

Codexのコマンド実行ツールで`atk agents wait --root-session-id <ROOT_SESSION_ID>`等の長時間待機する時は、シェル起動と追加待機の二層構造に合わせて待機が途中終了（終了コード3等）したら完了まで待機を継続し、委譲先を放置してターンを終えない。

## 注意点

### Codex固有の入出力

- パッチ適用やファイル書込では文字コード（UTF-8）と改行コード（原則LF、`.ps1`等は規約準拠）を変えないよう確認し、非対話CLI起動時は標準入力待ちで固まらないよう配慮する。
- `atk agents-exit-session`による自己終了が必要なセッションでは、親への返却や保存がすべて完了した後に呼び出す。

### 出力の上限と省略時の取り直し

- ツール出力が上限で省略された場合は、推測で補わず行範囲指定や`session-review-evidence`・一時ファイル保存を使って必要な箇所を正確に取り直す。

### 容量の区切りでの処置

- コンテキスト容量の上限が近づいた時は、無理に抱え込まず引き継ぎ記録（または4,000文字以内の作業契約）へ到達点と残作業を簡潔に書き残し、継続または交代へ引き継ぐ。

process-loopのオーケストレーターは容量の通知かスーパーバイザーの伝言を受けて交代する。
それ以外はホストの自動圧縮後も同じ会話で続ける。
圧縮のために別のApp Serverを起動して現在の会話へつなぎ直さない。
