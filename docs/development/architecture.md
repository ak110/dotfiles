# アーキテクチャ

本リポジトリはchezmoi管理のdotfilesリポジトリ。
主要なコンポーネントとその役割を以下に示す。

- `.chezmoiroot`でソースステート（`.chezmoi-source/`）とプロジェクトインフラを分離する
- `.chezmoi-source/`内がchezmoiのソースディレクトリ（`dot_`プレフィックス→`~/.*`にデプロイ）
- `.chezmoi-source/dot_claude/`: Claude Code用のユーザー設定。
  `~/.claude/`へデプロイする
- `.chezmoi-source/dot_codex/`: Codex用のユーザー設定。
  `~/.codex/`へデプロイする
- `.chezmoi-source/dot_gemini/`: Antigravity CLI用のユーザー設定（`GEMINI.md`と`antigravity-cli/skills/`）。
  `~/.gemini/`へデプロイする
- `agent-toolkit/`: Agent Plugins、Claude Code、Codexが共有するプラグインルートであり、OpenCode向けスキルと規範の原本（「agent-toolkitのホスト別配布」を参照）
- `agent-toolkit-codex/`: `agent-toolkit/`から生成するCodex向けプラグインルート。
  Gitで追跡せず、`update-dotfiles`のpost-applyが生成する
- `plugins/`: dotfilesユーザーが置く拡張ディレクトリ（Git追跡対象外）。
  直下の各プラグインの`.chezmoi-source/`と`post_apply.py`を本体反映後に名前順で適用する
- `bin/`: ユーザーのPATHへ追加して使うコマンド（「対象環境とスクリプトの配置」を参照）
- `completions/`: 事前生成したbash補完スクリプト。
  「bash補完（`completions/`）」を参照
- `docs/`: エンドユーザー向けガイド（`docs/guide/`）と開発者向け文書（`docs/development/`）
- `.claude/`: 本リポジトリの開発で使うClaude Codeのプロジェクト設定とプロジェクトスキル（配布対象外）
- `.claude-plugin/`: agent-toolkitを配布するマーケットプレイスの定義（`marketplace.json`）
- `.github/`: GitHub ActionsのワークフローとCIで使う共有アクション
- `pytools/`: Pythonコマンドラインツール群（`uv tool install`でインストール）
- `rust/`: Rust製コマンドラインツール群（CIでビルドしGitHub Releaseへ配布）
- `scripts/`: 開発とCIで使うスクリプトの置き場（prek・Makefile・pyfltr・CIから呼ぶ。エンドユーザー環境では実行しない）
- `libexec/`: エンドユーザー環境（LinuxとWindows）で他のプログラムから起動される実行ファイルの置き場（`bin/`のランチャー、systemd unit、Claude Codeのhook定義などが起動する）
- `share/`: エンドユーザー環境の処理が読むデータの置き場（Claude Code・Codexの管理対象設定、ユーザー環境変数など）
- テンプレートからリポジトリルートのファイルを参照する場合は`{{ .chezmoi.workingTree }}`を使用
  - 例: `{{ include (joinPath .chezmoi.workingTree "pyproject.toml") }}`

- [対象環境と補完](architecture-platforms.md)
- [ホスト別配布とOpenCode](architecture-distribution.md)
- [post-applyとPython依存環境](architecture-post-apply.md)
- [agents_serverとCodexへの配布](architecture-agents-codex.md)
- [ホーム設定の編集](architecture-home.md)
- [Antigravityへの配布](architecture-antigravity.md)

## 実行基盤の地図

実行基盤（`atk`、hook、agents_server、`atk serve`、WIキュー、process-loop、配布）を直す担当が、変更する値をどこで作り、どの操作で使い、失敗した後にどこから再開するかを、修正の前にたどるための地図である。
詳細の正本は各行の設計記録にあり、本節は境界と参照先だけを示す。
境界の正本や利用入口を変える変更は、その境界の設計記録と本節の該当行を同じ変更で更新する。
変更の計画では、本節から変わる事実の保持先（正本）・書き手・利用入口をたどり、`基盤の影響範囲:`の欄（`agent-toolkit:write-plan/references/plan-format.md`）へ書く。

| 領域 | 入口 | 扱う事実と正本 | 書き手 | 利用入口 | 失敗後に読む記録 | 詳細 |
| --- | --- | --- | --- | --- | --- | --- |
| CLI | `agent_toolkit/atk.py`のサブコマンド | 各コマンドの出力と終了コード（公開契約） | 各サブコマンドのモジュール | 手順書、hook、統括、画面 | 有限終了コマンドの保存出力 | [design-cli-execution.md](design-cli-execution.md)、[design-cli-launch.md](design-cli-launch.md) |
| hookと通知 | `agent_toolkit/hook.py`（イベントごとの別プロセス） | セッション状態、上り通知 | `_hooks`の各イベント処理、`notify.py` | ホストの会話（追加文脈・遮断） | セッション状態ファイル | [design-hooks-responsibility.md](design-hooks-responsibility.md)、[design-hooks-notices.md](design-hooks-notices.md) |
| agents_serverのMCP・サービス | `agents_server_mcp.py`（接続ごとの転送）と共有の管理サービス | 受付世代、会話の登録簿、実行資源 | 受付中の世代の状態writer | MCPツール、`atk agents`、statusline | 世代索引、登録簿 | [design-agents-server-service.md](design-agents-server-service.md)、[design-agents-server-modules.md](design-agents-server-modules.md) |
| agents_serverのbackend | `backends.py`のengine別実装 | turnの生イベントと終了結果 | 実行資源を持つ世代のbackend | 待機、結果の回収 | `results/`の保存結果 | [design-agents-server-backend.md](design-agents-server-backend.md)、[internals-agents-server-state-waiting.md](internals-agents-server-state-waiting.md) |
| `atk serve` | `atk serve`（HTTP、常駐） | 表示用の投影（正本は各領域の記録） | 各領域の記録の書き手 | ブラウザー、`atk serve versions` | 各領域の正本 | [design-serve-shell.md](design-serve-shell.md)、[operations-services.md](operations-services.md) |
| WIキュー | `atk wi`、private-notesのGit | WIの本文・状態・リース | `atk wi`の各操作（Git同期の排他内） | 選定、統括、画面 | private-notesのGit履歴 | [design-wi-queue.md](design-wi-queue.md) |
| process-loop | `atk wi process-loop run`の監督とLLMの統括 | 監督の記録、レーンの登録、WIのリース | 監督（記録）、統括が呼ぶ`atk`の操作（登録・リース） | 統括への伝言、`/intervene`、画面 | `process-loop/supervisor/`、レーンの登録、Git | [design-process-loop-llm-orchestrator.md](design-process-loop-llm-orchestrator.md)、[internals-agents-server-state-process-loop.md](internals-agents-server-state-process-loop.md) |
| 選定・計画検査・レーン統合 | 選定結果、`wi-processing-list-check`、`atk lane create`・`atk lane integrate` | 選定原本のレーン行、保存済み計画、統合記録 | 選定の担当、計画の保存、`_atk/lane.py` | レーン担当、統括、次の選定 | レーンの`integration`記録、保存済み計画 | [design-selection-workflow.md](design-selection-workflow.md)、[design-planning-lane-check.md](design-planning-lane-check.md)、[design-lane-integration.md](design-lane-integration.md) |
| 配布と稼働反映 | `update-dotfiles`（`libexec/update_dotfiles.py`）と`pytools/post_apply.py` | 導入した配布物のバージョン、稼働プロセスのバージョン | 導入は`post_apply.py`の工程、稼働は各サービスの起動 | `atk serve versions`、画面上部の表示 | `update-dotfiles logs`、サービスのjournal | [architecture-post-apply.md](architecture-post-apply.md)、[operations-update.md](operations-update.md)、[operations-services.md](operations-services.md) |

### 正本と写しの区別

次の組は別の事実であり、片方の値で他方を判定しない。
表示用の索引、控え、派生値は正本と書かない。

- 論理所有、実際の起動元、受付世代: 担当・レーン・リースの論理所有は監督の会話IDにあり（[交代](design-process-loop-llm-orchestrator.md#交代)）、実際の起動元は登録簿の`launcher_session_id`、要求を受け付ける世代は世代索引にある（[受付・状態writer・実行資源の移譲](design-agents-server-service.md#受付状態writer実行資源の移譲)）。
- 結果の原本、配送の証拠、受領の証拠、投影: 終了結果は`results/`、待機が案内した鍵は`wait-journal/`、上り通知は`notices/`にあり、hook・statusline・画面はこれらの投影である（[待機と終了結果・通知](internals-agents-server-state-waiting.md#待機と終了結果通知)、[索引と状態表示](internals-agents-server-state-projection.md#索引と状態表示)）。
- 現在の割当と凍結した統合対象: 選定原本のレーン行は現在の割当、保存済み計画の`related_wis`とレーンの`integration`記録は凍結した統合対象である。
- 配布済みのバージョンと稼働中のバージョン: 導入した配布物のバージョンと、稼働プロセスが起動時に確定したバージョンは別に観測する（[公開単位ごとの反映と稼働中のバージョンの確認](operations-services.md#公開単位ごとの反映と稼働中のバージョンの確認)）。

### たどり方の例

- 担当のturn終了が監督から統括へ届く経路: 担当のturn終了はbackendが`results/`へ保存し、監督の`atk agents wait`（呼出元は監督）が受け取る。
  監督は`end-<連番>`の項目として`process-loop/supervisor/`へ写してから統括へ伝言を送り、本文の受理を確かめて項目を消す（[起こし方の形](design-process-loop-llm-orchestrator.md#起こし方の形)）。
  統括の画面表示は投影であり、届いたかは監督の記録と配送の結果で確かめる。
- 割当追加を間に置く統合: 凍結した計画の後に同じレーンへAWIを足すと、選定原本の割当は増えるが、保存済み計画の`related_wis`は変わらない。
  `wi-processing-list-check`は`--added-wi`と`--prior-plan`で両方を照合し、`atk lane integrate`は統合記録の入力で最終化する（`agent-toolkit:write-plan/SKILL.md`「計画構造の自動チェック」）。
- 配布後の稼働中のバージョン: `update-dotfiles`は配布物を導入し、`atk serve`は再起動して稼働中のOIDを確かめる。
  agents_serverは次の接続か世代交代まで旧世代が受け付けることがあり、`atk serve versions`が公開OIDと稼働中の世代を比べる。
  導入の成功だけで稼働中のバージョンの一致を判断しない。

### 境界をまたぐ依存

モジュールの層と、境界の内部への依存を検査する仕組みは[パッケージ構成と起動層の設計記録](design-packages-layout.md)にある。
既存の越境を減らす段階計画は同書「境界をまたぐ依存の検査と段階計画」に置く。
