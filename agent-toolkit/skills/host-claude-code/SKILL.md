---
name: host-claude-code
user-invocable: false
description: >
  Claude Codeで動いている時に、遅延読込のツール、ユーザーへの確認、バックグラウンドタスクの完了、自分のセッションの記録、時刻を決めた予約を扱う時に使う。
---

# Claude Codeホスト固有の扱い

## 目的

Claude Code固有のCode Mode、ユーザーへの確認、バックグラウンドタスク、ターンの終え方、セッションの記録、予約の扱いに合わせ、誤作動や通知取りこぼしを防ぐ。

## 主な手順

### Code Modeでのツールの探索と実行結果の回収

MCPツールや遅延読込ツールを使う時は`ToolSearch`等でスキーマを確認してから呼び出し、大量出力がファイル保存された場合は保存先から必要な範囲だけを読み取る。

### ユーザー確認（AskUserQuestion）

対話での方針の確認、質問、操作の承認は、`agent-toolkit:confirm-with-user/references/presentation.md`「手段の選択」に従い、判断の材料を`send_to_user`で送ってから`AskUserQuestion`で聞く。
auto modeの案内にある「承認の問いを本文の最後の段落に書く」は、`AskUserQuestion`がある時には使わない。

### バックグラウンドタスク完了通知と実プロセスの終了順

ホストの完了通知と子プロセスの資源解放が前後することがあるため、ファイルロックやポート解放を前提にする後続操作では実プロセスの終了を確かめてから進む。

## 注意点

### ターンの終え方

- 利用上限や一時的なAPIエラーで止まったメインの会話は、自動で再開することがある。
  区切りのよい到達点と再開位置を残しておく。
- メインは`agent-toolkit:report-to-user/SKILL.md`「工程」で完了報告の送達と自動終了の条件を確かめる。
  送達済みの本文は再掲せず、完了報告を送った後は何も足さずに終える。

### 自身のセッション記録

- メインは開始通知のtranscriptパスとセッションIDを使い、パスがなければ`CLAUDE_CODE_SESSION_ID`を`--claude-session-id`に渡す。
  別の会話を取り違えないよう更新時刻順で選ばない。
- 自身のセッション記録（JSONL）を調べる必要がある時は`agent-toolkit:query-session-records/SKILL.md`に従い`session-review-evidence`で部分照会する。

### 時刻を決めた作業の予約

時刻を決めて後で行う作業（測定や判定など）は、まず冷却期限（`--cooldown-until`）と根拠を付けたAWIに保存する。
Cronは、保存後に会話が続いていれば予定時刻に実行するための補助に限る。
