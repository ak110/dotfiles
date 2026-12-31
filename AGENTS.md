# AGENTS.md: dotfiles

守る結果: このリポジトリで作業する担当が適切な規範とスキルを選び、配布先のユーザー環境を壊さずに検証済みの変更を届ける。

dotfilesは、chezmoiで `.chezmoi-source/` を `~/.*` に配布し、小さなCLIと、Claude Code・Codex・Antigravityで共有するプラグインを提供する。
使い方だけを尋ねられたら案内して終え、作業を求められたら品質基準は `agent-basics`、WI・委譲・認可・完了報告は `agent-toolkit`、dotfiles固有の判断は下表から選ぶ。

このリポジトリのコマンド（`update-dotfiles`など）はユーザーが使うツールである。
`atk`のサブコマンド・オプション・画面を変える・残す・撤去するときや、その要否を判断するときは、`docs/development/concepts-user-entrypoints.md`を読む。
設計・実装・レビューでは同じユーザーの悪意あるプロセスやUACを越える攻撃を脅威モデルに含めず、通常の操作ミス・競合・境界エラーを対象にする。
Pythonは標準ライブラリだけの簡単な確認なら `uv run --no-project python`、プロジェクトのモジュールや依存を使うなら `uv run --frozen python` で起動する（規範中の `python -c` も同じ）。

## 変更する対象から選ぶ

本リポジトリ専用のスキルは `.claude/skills/` にある。
変更する対象のスキルを選び、次に実行する操作に必要なスキルを重ねて使う。

| 対象 | スキル |
| --- | --- |
| `agent-toolkit/`・`agent-basics/`と`.claude-plugin/marketplace.json`の編集、配布採番・フック・役割文書・権限設定、評価セット比較 | `agent-toolkit-edit` |
| エージェント向け文書と`docs/development/concepts*.md`の改訂と追従、規範か`concepts*.md`を変えるWIの起草・投入前レビュー・実行レビュー、自セッションへの適用 | `edit-dotfiles-norms` |
| ロールが使うファイル群、配布元と配布先の対応 | `dotfiles-repo-layout` |
| `pytools/`、`scripts/`、`libexec/`、`bin/`、`rust/`の配置と実装、LinuxとWindowsのペアファイルの同期 | `pytools-edit` |
| 並行更新・レーン・スーパーバイザー・担当の総当たり試験 | Git同期: `git-sync-interleavings` / 操作承認: `operation-approval-interleavings` / レーン: `lane-allocation-interleavings` / スーパーバイザー: `process-loop-supervisor-interleavings` / ランナーの担当: `runner-agent-interleavings` |

`agent-basics` は分野やプロジェクトを問わず配る汎用の品質基準で、内容の採否と置き場所は `agent-toolkit-edit` の「配布物としての記述方針」で決める。

## 実行する操作から選ぶ

| 操作 | スキル |
| --- | --- |
| `ui-ux-review`の起動前と、担当自身が検証を始める前 | `.claude/skills/develop-dotfiles/references/browser.md`「atk serveの画面と実ブラウザー」と`docs/development/concepts-user-entrypoints.md`「ユーザー像」「画面の表示」を読む |
| 環境・worktreeの準備、依存更新、整形、検証の選定・実行・取り込み・`公開前チェック`、コミット方針、画面・実ブラウザー検証、ホスト本体のバイナリ検索 | `develop-dotfiles` |
| dotfilesを含む `process-wi` の所要目標と完成条件の適用 | `develop-dotfiles` |
| `atk` のCLIを変更し、実際の操作で確かめる | `verify` |
| 稼働中のホストの負荷（load average、CPUの使用）を下げる調査・WIの起草・実装。`atk serve`など1つのプログラムか処理だけが重いという報告も含む | 先に`docs/development/design-performance-regression.md`「稼働中のホストの負荷を直すとき」を読む |
| `develop` と `master` のリリース運用、周期に沿った判定と実施 | `release-dotfiles` |
| PRのマージと、その後のブランチ同期・CI・必要なリリースの検収 | `merge-pr` |

## 外部MCP経由の作業

Desktop Commanderなどの外部MCP経由で作業するときは、先に`docs/development/operations-desktop-commander.md`「AIエージェントからdotfilesを操作する」を読む。

## 主要な流れ

ユーザーが常に動くことを期待する流れ（process-loop、update-dotfiles、WIの投入と同期、別環境へのWIの移送、委譲、フック）は、一覧`scripts/golden_paths.json`にそれぞれの持ち主のファイルと試験を載せている。
流れの持ち主のファイルを変えたら、一覧の`tests`のうち当たった流れの試験を実行する（`golden_paths_invariant_test.py`は`レビュー前チェック`が実行する）。
流れの追加・削除と一覧の追従は`agent-basics:lock-golden-paths`、設計と経緯は`docs/development/design-golden-paths.md`に従う。

## 記録の所在

経緯、根拠、構造の記録は`docs/development/index.md`から選ぶ。
障害と撤去した仕組みの経緯はコミット本文にあり、`git log --grep`で引く。
条文の根拠となる検証の日付、バージョン、再検証の手順は`docs/development/audit-records.md`にある。
