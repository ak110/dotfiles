# 実ブラウザーの試験とコマンド

| 目的 | データ・代表操作・結果 | 既存テスト（`agent-toolkit/agent_toolkit/_atk/serve/`配下） |
| --- | --- | --- |
| WIの登録・回答・編集・状態変更と外部更新時の入力保持 | 隔離WIを開き本文を編集・保存し、表示と保存本文・状態を確かめる。画面制御だけの代用と製品更新・実保存の保証を区別する | `browser_wi_mutation_test.py`と`browser_support_test.py`、共有fixtureは`agent-toolkit/agent_toolkit/_testing/serve_browser_wi_support.py` |
| 計画の選択・本文・図・変更反映 | 一時計画を一覧から選択し、本文更新後の描画を確認する | `browser_plans_test.py` |
| 保存済み会話の一覧・検索・選択・発話とツール入力 | 両engineのfixtureを使い、会話を検索・選択して内容を確認する | `browser_sessions_test.py` |

## 手動検証の公開操作

| 対象 | コマンド・場所 |
| --- | --- |
| 通常のCLIの隔離起動 | `uv run --frozen python -m agent_toolkit._atk.serve.browser_support_test cli <一時領域の絶対パス> --port <空きポート>` |
| 合成データを使う試験用アプリ | 同コマンドの `cli` を `fixture` にした形式 |
| Chromiumとシステム依存、Ubuntu/Debian用PowerShell | `make setup-browser`、 `make setup-pwsh`（端末所有者向け） |
| ブラウザーバイナリ | `~/.cache/ms-playwright` |
| Trace Viewer | `uv run --frozen playwright show-trace <trace.zipの絶対パス>` |

手動の起動は`timeout <秒> uv run ...`で包んで背景で起動し、同じシェルで直後に`$!`でその`timeout`のPIDを控える。
止める時はそのPIDだけへ`kill`を送り、`timeout`、`uv`、`python`、`--isolated-child`付きの`python`の4段のPIDが全て終わったことを`ps`で確かめてから一時領域を回収する。
パターン一致の`pkill`・`killall`はhookが遮断する。

時刻の検証データの例: 数分前・前日の23時台・数日前に更新したWI、冷却中のWI、日付をまたいだ会話。
ローカルの失敗証拠はmanaged-tempの保持期限内、CIではブラウザー失敗証拠のartifactにある。
