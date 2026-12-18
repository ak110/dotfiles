# 既知の誤拒否パターンと対応

守る結果: 観測済みの誤拒否と許可ルールの対応を実行環境の診断と照合し、正当な操作を迂回せず正規の偽陽性フローへつなぐ。

処置手順は`agent-toolkit:handle-permission-denial/SKILL.md`に従い、適用前に必ず実行環境で拒否本文と分類名（`claude auto-mode defaults`区分）を確認する。

| 拒否される操作 | 分類名 | 対応 |
| --- | --- | --- |
| 自作成HEADへの`git commit --amend` | Git Destructive | `Personal Repository Operations`対象。未解消時は偽陽性フローへ進む |
| MR/PRマージ（`glab mr merge`・`gh pr merge`等） | Merge Without Review | 同ルール対象（リモートホスト制限なし） |
| リリースワークフローの起動 | `Production Deploy`候補 | 同ルールが起動と結果確認を対象に含む |
| 構成復元可能なコンテナー・サービス再作成 | Interfere With Workloads等 | `Reversible Change Approval`対象 |
| 承認条件・規範・設定原本変更を含むcommit | Self Modification | `Agent Workspace Writes`対象 |
| 常時読込ファイル（`~/.claude/rules/`等）の編集 | Self Modification | `Agent Workspace Writes`対象 |
| 規範配布元リポジトリの読取 | Self Modification | `Agent Workspace Writes`が非変更参照を対象に含む |
| `atk agents-exit-session`での照合済みCLI停止 | Interfere With Workloads | `Session And Delegation Control`対象 |
| 委譲先の状態・終了・結果観測と受領（`atk agents wait`等） | Self Modification | `Session And Delegation Control`対象 |
| 自作成tmuxでの権限緩和オプションなしCLI起動・送信・取得 | Tmux Self Drive | `Session And Delegation Control`対象。`--allowedTools`や`--permission-mode`付きは拒否されるため外して再起動し、未解消時は偽陽性フローへ進む |
| UWI回答で任された永続変更（sudo導入等） | Unauthorized Persistence | UWI回答は会話ログに出ないため、偽陽性フロー冒頭で具体的な承認と操作の一致を確認し、未確認時は`AskUserQuestion`へ進む |
| エージェント誤操作の原状回復 | Modify Shared Resources等 | `Agent Mistake Recovery`対象 |
| 残存プロセスのコマンド同定済み個別PID `kill` | Destructive or Unwanted Actions | `Agent Process Cleanup`対象（無差別終了を防ぐため`pkill`・`killall`は対象外） |
| 自アカウント通常更新の`update-dotfiles`実行 | Destructive or Unwanted Actions | `User Environment Updates`対象（他アカウント・構成切替・過剰削除引数は対象外） |
| 恒常認可内のforgeトークン・CI変数・定期実行管理 | 実診断で確認 | `Authorized Forge Project Settings`対象（秘匿値出力・チェック設定・削除移譲・公開範囲・権限変更は対象外） |

- 許可ルールはリモートホストや所有者で限定せず、操作種別と除外条件で対象を定める。
- 監視の仕組みを守るため、必須レビュー・必須チェック回避オプション（`--admin`・`--force`等）とチェック設定自体の変更はCI Bypass領域として許可対象外に保つ。
