# 実ブラウザーの試験とコマンド

| 目的 | データ・代表操作・結果 | 既存テスト（`agent-toolkit/agent_toolkit/_atk/serve/`配下） |
| --- | --- | --- |
| WIの登録・回答・編集・状態変更と外部更新時の入力保持 | 隔離WIを開き本文を編集・保存し、表示と保存本文・状態を確かめる。画面制御だけの代用と製品更新・実保存の保証を区別する | 登録は`browser_wi_creation_test.py`、編集・状態変更は`browser_wi_mutation_test.py`。共有fixtureは`agent-toolkit/agent_toolkit/_testing/`の`serve_browser_support.py`（ブラウザーと試験用アプリの起動）、`serve_browser_harness_support.py`（画面の試験の補助）、`serve_browser_wi_support.py`（WIの合成データ） |
| 計画の選択・本文・図・変更反映 | 一時計画を一覧から選択し、本文更新後の描画を確認する | `browser_plans_test.py` |
| 保存済み会話の一覧・検索・選択・発話とツール入力 | 両engineのfixtureを使い、会話を検索・選択して内容を確認する | `browser_sessions_test.py` |

## 手動検証の公開操作

| 対象 | コマンド・場所 |
| --- | --- |
| 製品の`atk serve`を合成データで隔離起動する | 空のディレクトリを先に作り、`uv run --frozen python -m agent_toolkit._testing.serve_browser_manual cli <その空のディレクトリの絶対パス> --port <空きポート>`。`http://127.0.0.1:<空きポート>/`を開く。中身のあるディレクトリは拒否される |
| 製品のCLIを通さず、画面の試験と同じ試験用アプリを合成データで起動する | 同コマンドの `cli` を `fixture` にした形式（空のディレクトリの要件と確認先は同じ） |
| Chromiumとシステム依存、Ubuntu/Debian用PowerShell | `make setup-browser`、 `make setup-pwsh`（端末所有者向け） |
| ブラウザーバイナリ | `~/.cache/ms-playwright` |
| Trace Viewer | `uv run --frozen playwright show-trace <trace.zipの絶対パス>` |

時刻の検証データの例: 数分前・前日の23時台・数日前に更新したWI、冷却中のWI、日付をまたいだ会話。
ローカルの失敗証拠はmanaged-tempの保持期限内、CIではブラウザー失敗証拠のartifactにある。
