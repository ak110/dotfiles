# dotfilesの画面とブラウザー

画面を検証する担当は、ユーザーの操作が表示や保存まで届くことを実ブラウザーで確かめ、実利用のデータと検証用のデータを分ける。

## 画面とブラウザー

### 変更範囲に対応する試験

画面の確認は、目的に合う既存のテストとfixtureを選び、`make test-browser`の準備・起動の条件で実行する。
期待値・セレクター・起動の実装とテスト名の一覧は、テスト側の定義を基準にする。

| 目的 | データ・代表操作・結果 | 既存テスト（`agent-toolkit/agent_toolkit/_atk/serve/`配下） |
| --- | --- | --- |
| WIの登録・回答・編集・状態変更と外部更新時の入力保持 | 隔離WIを開き本文を編集・保存し、表示と保存本文・状態を確かめる。画面制御だけの代用と製品更新・実保存の保証を区別する | `browser_wi_mutation_test.py`と`browser_support_test.py`、共有fixtureは`agent-toolkit/agent_toolkit/_testing/serve_browser_wi_support.py` |
| 計画の選択・本文・図・変更反映 | 一時計画を一覧から選択し、本文更新後の描画を確認する | `browser_plans_test.py` |
| 保存済み会話の一覧・検索・選択・発話とツール入力 | 両engineのfixtureを使い、会話を検索・選択して内容を確認する | `browser_sessions_test.py` |

- `atk serve`のブラウザーUI、ブラウザー経由でアクセスされるサーバー側の処理、静的ファイル、実ブラウザーテストを変えたら、`make test-browser`と同じ条件で変更が及ぶ操作を確かめる。
  レーンの実行と証拠の渡し方は`.claude/skills/develop-dotfiles/references/verification-execution.md`「レーンのブラウザー受入」に従う。
  必須Chromiumの証拠は `atk lane verify-project` で作成・事前確認し、同じ証拠索引を統合に渡す。
  代表操作は選んだテストの入力とassertionへ対応付け、表示だけでなくテストが観測する最終の成果を確かめる。
- `make setup-browser`（Chromiumとシステム依存パッケージ）と`make setup-pwsh`（Ubuntu/Debian向けPowerShell）は、ユーザーが自分の端末で実行する初期セットアップである。
  エージェントは`make test-browser`の前提の不足を検知したら、システム依存パッケージの導入をユーザーに任せ、不足する前提と未実施の検証項目を報告する。

### 手動で描画を確かめる

- 手動で描画を確認する時は、空の一時ディレクトリを作り、
  `uv run --frozen python -m agent_toolkit._atk.serve.browser_support_test cli <一時領域の絶対パス> --port <空きポート>`で前景起動する。
  試験用のアプリを直接組み立てる場合は`cli`を`fixture`に替える。
  いずれも子プロセスでホームと状態を隔離してからimportする。
  起動前にWI・索引、計画ルート、セッション記録・キャッシュ、計測ログの実体パスを調べ、一時領域外のパスや実リモートを拒否する。
  CLIで起動する場合は本番と同じ設定解決を使い、現行と旧形式の両方の設定ファイルが一時領域内にあることも確かめる。
  Web Pushを無効にし、ホストのサービスを操作する週次処理は起動しない。
  試験用アプリは合成のWI・計画・セッション記録と代替操作を使う。
  時刻の表示を確かめる時は、数分前・前日の23時台・数日前に更新したWI、冷却中のWI、日付をまたいだ会話を使う。
  手動で起動したプロセスは`agent-toolkit:run-commands/SKILL.md`「待機とバックグラウンド実行」に従い、参照を終えた一時データは`agent-toolkit:run-commands/references/managed-temp.md`「作業用ディレクトリ」に従う。
- 描画結果の確認には、ブラウザー操作ツールのほかに、`pyproject.toml`の依存にあるPlaywrightのPythonパッケージ（`uv run --frozen python`経由）も使える。
  導入済みのブラウザーバイナリは`~/.cache/ms-playwright`で確かめる。

### 失敗時の描画と操作を調べる

- pytestの末尾またはCIのjob要約の「ブラウザー試験の失敗」で、最初に失敗した段階と保存された証拠を確かめる。
  証拠があれば保存先から`failure.txt`と`*-trace.zip`を取得し、`uv run --frozen playwright show-trace <trace.zipの絶対パス>`でTrace Viewerを開く。
  CIではブラウザー失敗証拠のartifactから取得し、ローカルの証拠はmanaged-tempの保持期限内に確かめる。
