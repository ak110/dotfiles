---
name: host-claude-code
user-invocable: false
description: >
  Claude Codeで動いている時に、固有のツール・通知・hook・セッション間の連絡を扱う時に使う。
---

# Claude Codeホスト固有の扱い

## 目的

Claude Code固有のツール入出力、バックグラウンドタスク、Code Mode、hook発火、ターン終了規約に合わせ、誤作動や通知取りこぼしを防ぐ。

## 主な手順

### Code Modeでのツールの探索と実行結果の回収

MCPツールや遅延読込ツールを使う時は`ToolSearch`等でスキーマを確認してから呼び出し、大量出力がファイル保存された場合は保存先から必要な範囲だけを読み取る。

### ユーザー確認（AskUserQuestion）

Claude Codeでは方針を`send_to_user`で送り、成功後に`AskUserQuestion`で「〇〇のようにするつもりだが進めてよいか。ほかに要望はあるか」と聞く（`確認区分: 方針の認識合わせ: <方針の要旨>`）。
ツールのないホストでは本文で聞く。

対話セッションで選択肢付きの確認する時は`agent-toolkit:confirm-with-user/SKILL.md`に従い、UIの入力欄だけに頼らず応答本文にも質問と選択肢の要旨を明記する。

### バックグラウンドタスク完了通知と実プロセスの終了順

ホストの完了通知と子プロセスの資源解放が前後することがあるため、ファイルロックやポート解放を前提にする後続操作では実プロセスの終了を確かめてから進む。

## 注意点

### ターンの終え方

- メインは`agent-toolkit:report-to-user/SKILL.md`「工程」で完了報告の送達と自動終了の条件を確かめ、送達済みの本文を再掲しない。

### 自身の会話の記録

- メインは開始通知のtranscriptパスとセッションIDを使い、パスがなければ`CLAUDE_CODE_SESSION_ID`を`--claude-session-id`に渡す。
  別の会話を取り違えないよう更新時刻順で選ばない。
- 自身の会話トランスクリプト（JSONL）を調べる必要がある時は`agent-toolkit:query-session-records/SKILL.md`に従い`session-review-evidence`で部分照会する。

### 時刻を決めた作業の予約

時刻を決めて後で行う作業（測定や判定など）は、まず冷却期限（`--cooldown-until`）と根拠を付けたAWIに保存する。
Cronは、保存後に会話が続いていれば予定時刻に実行するための補助に限る。
