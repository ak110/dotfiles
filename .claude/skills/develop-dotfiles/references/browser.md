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
| 製品のCLIを通さず、画面の試験と同じ試験用アプリを合成データで起動する | 同コマンドの `cli` を `fixture` にした形式（空のディレクトリの要件と確認先は同じ）。2台目のホストは応答を合成し、`ssh`は記録して失敗する代わりに置き換えるため、起動ログに接続の失敗が出る |
| 短い表示の観測（共有の実行枠を待たない） | 上の`fixture`の形式で起動し、`uv run --frozen playwright screenshot --viewport-size 390,844 --wait-for-timeout 2000 http://127.0.0.1:<空きポート>/<画面のパス> <保存先.png>`で撮る。操作を伴う観測は同じ起動先へPlaywrightのスクリプトから接続する。必須の画面試験（`-m browser`）の代わりにはしない |
| Chromiumとシステム依存、Ubuntu/Debian用PowerShell | `make setup-browser`、 `make setup-pwsh`（端末所有者向け） |
| ブラウザーバイナリ | `~/.cache/ms-playwright` |
| Trace Viewer | `uv run --frozen playwright show-trace <trace.zipの絶対パス>` |

手動の起動は`timeout <秒> uv run ...`で包んで背景で起動し、同じシェルで直後に`$!`でその`timeout`のPIDを控える。
止める前に`ps`でそのPIDの子孫（`uv`、`python`、`--isolated-child`付きの`python`）のPIDも控え、`timeout`のPIDだけへ`kill`を送り、控えた全PIDが終わったことを確かめてから一時領域を回収する。
パターン一致の`pkill`・`killall`はhookが遮断する。
`atk serve`は静的資産（`agent-toolkit/agent_toolkit/_atk/serve/static/`）を起動時に読み込むため、資産を変えたら描画を確かめる前に手動の起動を止めて起動し直す。

ローカルの失敗証拠はmanaged-tempの保持期限内、CIではブラウザー失敗証拠のartifactにある。

CIの画面試験（`browser-e2e`）の失敗をCIと同じコンテナーで再現するときは、`docs/development/development.md`「CI環境のDocker再現検証」の起動形（`--entrypoint bash --user root`、読み取り専用の複製元と専用ボリューム）を使う。
画面試験では、CIのjob（`.github/workflows/ci.yaml`の`browser-e2e-shards`）に合わせて`--init`と`--env PYTHONDEVMODE=1 --env UV_FROZEN=1 --env UV_PYTHON=3.15`を加える。
コンテナー内の準備は`.github/actions/ci-browser-e2e/action.yml`の手順と同じである。
複製の後に`apt-get update`、`apt-get install -y --no-install-recommends make`、`uv sync --all-groups --all-extras`、`make setup-browser`を実行する。
個別の試験を確かめるときは、`uv run pytest -m browser <試験ファイル> -o addopts='' -p no:cacheprovider -p agent_toolkit._testing.pytest_plugin`で実行する。
`addopts`を空にしないと既定の並列実行が残り、コンテナー内では起動準備が時間切れで失敗することがある。
CIでは個々の試験を90秒（`PYTEST_TIMEOUT=90`）、依存の導入から結果の保存までを16分、準備を含むジョブ全体を22分（`browser-e2e-shards`の`timeout-minutes: 22`）で打ち切る。
ジョブの上限は、コンテナーの初期化などに365秒、依存の導入から終了までに両分割の各工程の最長時間（608秒＋終了処理5秒）の1.5倍を見込み、分単位に切り上げた。
試験の失敗箇所と例外は、全件の終了を待たずに `PYTEST_REPORT_FAILURES_IMMEDIATELY=1` でログへ出す。
試験単位の時間切れや分割に関わる失敗は、`ci-browser-e2e/action.yml`の「ブラウザーE2E」と同じ条件で再現する。
`--env PYTEST_TIMEOUT=90 --env PYTEST_REPORT_FAILURES_IMMEDIATELY=1`を加え、対象を`agent-toolkit/agent_toolkit/_atk/serve`全体にして、失敗したjobの`--test-shard=<番号>/2`を付ける。
個々の試験は90秒未満でもjob全体が上限を超えて取り消された場合は、この再現では同じ条件にならない。
CIのjobのログで、準備の各段と試験の所要、最後に動いていた試験を確かめ、手元では同じ分割の合計所要を測って比べる。
