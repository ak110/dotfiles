# AGENTS.md: dotfiles

守る結果: このリポジトリで作業する担当が適切な規範とスキルを選び、配布先のユーザー環境を壊さずに検証済みの変更を届ける。

dotfilesは、chezmoiで `.chezmoi-source/` を `~/.*` に配布し、小さなCLIと、Claude Code・Codex・Antigravityで共有するプラグインを提供する。
使い方だけを尋ねられたら意図しない変更による環境汚染を防ぐため案内して終え、作業を求められたら品質基準は `agent-basics`、WI・委譲・認可・完了報告は `agent-toolkit`、dotfiles固有の判断は下表から選ぶ。

このリポジトリのコマンド（`update-dotfiles`など）はユーザーが使うツールである。
`atk`の入口（サブコマンド・オプション・画面）を変える・残す・撤去するときや、その要否を判断するときは、`docs/development/concepts-user-entrypoints.md`を読む。
過剰な防御による実装肥大化を防ぐため、設計・実装・レビューでは同じユーザーの悪意あるプロセスやUACを越える攻撃を脅威モデルに含めず、通常の操作ミス・競合・境界エラーを対象にする。
Pythonは標準ライブラリだけの簡単な確認なら `uv run --no-project python`、プロジェクトのモジュールや依存を使うなら `uv run --frozen python` で起動する。
規範中の `python -c` は呼び方の例であり、環境差による起動失敗を防ぐため実行ファイル `python` の存在を前提にせず上記の `uv run` を使う。

## 変更する対象から選ぶ

本リポジトリ専用のスキルは `.claude/skills/` にある。
まず変更する対象からスキルを選び、次に実行する操作に必要なスキルを重ねて使う。

| 対象 | スキル |
| --- | --- |
| `agent-toolkit/`・`agent-basics/`と`.claude-plugin/marketplace.json`の編集、配布採番・hook・役割文書・権限設定、評価セット比較 | `agent-toolkit-edit` |
| エージェント向け文書の改訂と追従、自セッションへの適用 | `edit-dotfiles-norms` |
| ロールが使うファイル群、配布元と配布先の対応 | `dotfiles-repo-layout` |
| `pytools/`、`scripts/`、`libexec/`、`bin/`、`rust/`の配置と実装 | `pytools-edit` |
| LinuxとWindowsのペアファイルの同期 | `sync-platform-pair` |
| 並行更新・世代交代・レーン・スーパーバイザー・転送再接続・引き取りの網羅検査 | Git同期: `git-sync-interleavings` / 操作承認: `operation-approval-interleavings` / 更新準備: `service-update-interleavings` / レーン: `lane-allocation-interleavings` / スーパーバイザー: `process-loop-supervisor-interleavings` / 転送再接続: `forward-reconnect-interleavings` / 引き取り・待機: `rotation-receipt-interleavings` / runnerの担当: `runner-agent-interleavings` |

`agent-basics` は分野やプロジェクトを問わず配る汎用の品質基準である。
単体で使うエンドユーザーの汎用性を損なわないため、dotfilesや姉妹プロジェクトで扱うかどうかで内容の採否を決めず、特定のツールや運用に依存する内容はプロジェクト側へ置く。
詳しくは `agent-toolkit-edit` の「配布物としての記述方針」に従う。

## 実行する操作から選ぶ

| 操作 | スキル |
| --- | --- |
| 環境・worktreeの準備、依存更新、整形、検証の選定・実行・統合・公開前チェック、commit方針、画面・実ブラウザー検証、ホスト本体のバイナリ検索 | `develop-dotfiles` |
| dotfilesを含む `process-wi` の所要目標と完了条件の適用 | `develop-dotfiles` |
| `atk` のCLIを変更し、実際の操作で確かめる | `verify` |
| 稼働中のホストの負荷（load average、CPUの使用）を下げる調査・WIの起草・実装。`atk serve`など1つの部品だけが重いという報告も含む | 先に`docs/development/design-performance-regression.md`「稼働中のホストの負荷を直すとき」を読む |
| `develop` と `master` のリリース運用、周期に沿った判定と実施 | `release-dotfiles` |
| PRのマージと、その後のブランチ同期・CI・必要なリリースの検収 | `merge-pr` |

## 外部MCP経由の作業

Desktop Commanderなどの外部MCP経由で`atk`を実行するときは、環境変数`AI_AGENT=1`と`CLAUDE_CODE_SESSION_ID`を設定する。
`CLAUDE_CODE_SESSION_ID`には会話の最初に作ったUUIDを1つ入れ、その会話の全ての呼び出しで同じ値を使う。
外部MCPの呼び出しは約60秒で時間切れになるため、`start_process`の`timeout_ms`は30000以下にし、長いコマンドは出力と終了コードをファイルへ書き出して完了を確かめる。
設定と実行の例は`docs/guide/desktop-commander-mcp.md`「AIエージェントからdotfilesを操作する」にある。

## 重要経路

ユーザーが常に動くことを期待する流れ（process-loop、update-dotfiles、WIの投入と同期、別環境へのWIの移送、委譲、hook）は、一覧`scripts/golden_paths.json`に持ち主のファイルと経路の試験を載せている。
経路の持ち主のファイルを変えたら、`uv run --frozen pytest golden_paths_invariant_test.py`と、一覧の`tests`のうち当たった経路の試験を実行する。
CIは作業ブランチへのpushで当たった経路の試験を選び、skip・収集0件・指定の不在を失敗にする。
経路の追加・削除と一覧の追従は`agent-basics:lock-golden-paths`、設計と経緯は`docs/development/design-golden-paths.md`に従う。

## 記録の所在

経緯、根拠、構造の記録は`docs/development/index.md`から選ぶ。
主な索引は、構成の`architecture.md`、運用の`operations.md`、設計の`design.md`、ユーザーが決めた目的・要件・選好・認可の`concepts.md`である。
障害と撤去した仕組みの経緯はcommit本文にあり、`git log --grep`で引く。
各規範の条文が根拠とする検証の日付、バージョン、再検証の手順は`docs/development/audit-records.md`にある。
