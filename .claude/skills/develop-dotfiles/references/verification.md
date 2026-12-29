# dotfilesの検証方式と計測例

守る結果: 変更の影響を受ける操作から過不足なく試験を選び、実環境データを汚染せずに検証する。

## テスト配置

テストの要否は`agent-basics:testing-standards/SKILL.md`、検証単位は`agent-basics:testing-standards/references/test-scope.md`「検証単位の選定」、期待値の出所は同資料「期待値の出所とテストレイヤー」に従う。

- テストは対象の近くに置く。
  Pythonモジュールの単体テストは同じディレクトリの`<name>_test.py`、実物を読むテストは対象と同じか最も近い上位のディレクトリに置き、離れた配置の理由はコミット本文に残す。
- 試験を別のファイルへ移すか改名する時は、本書「pytest分割の所要記録更新」の3つの記録も同じ変更で直す（漏れてもチェックは失敗せず、CIの分割が偏る）。
  試験ごとの2つの記録は行を新しいファイル名へ替え、`test_file_seconds.json`はファイルの所要を、移した試験と残した試験の所要の比で分ける。
- 複数の領域にまたがる不変条件のテスト（横断テスト）は`*_invariant_test.py`として動作テストと分ける。
- 共通ヘルパーは`pytools/_internal/_test_helpers.py`、直下の`_test_helpers.py`、`scripts/_scripts_test_helpers.py`に置き、モジュール名を重ねない。
  `agent-toolkit/`のテストは`pytools/_internal/`を参照しない。
  配布境界の依存混入を防ぐため、共通処理は`.claude/skills/agent-toolkit-edit/references/implementation.md`「agent_toolkitパッケージの配置と層」の`_testing`パッケージに置く。
- 隔離は`agent-toolkit/agent_toolkit/_testing/isolation.py`の共通の仕組みだけを使う。
  ホーム・設定・保存先はテストごとの一時ディレクトリを指すため、保存先の解決関数（`state_dir`など）の差し替えや`HOME`・XDG・`AGENT_TOOLKIT_PRIVATE_NOTES`の再設定は行わない（試験が用意した場所を入力として渡すときを除く）。
  裏の処理（private-notesの同期、掃引、利用枠の取り直し）は、許可しない限り止まっており、観測する試験だけが同モジュールの`allow_owned_background_sync`・`allow_automatic_sweep`・`allow_usage_refresh`で許可する。
- 実際のGit操作を伴うテストは、状態をテスト自身の一時リポジトリに作ってすべてのGitコマンドで対象を明示し（`_testing/git_repository.py`）、cwdは実行元リポジトリのルートのまま保つ。
- 実OSのプロセス走査、実インストーラー、SSH、ループバック以外への接続は、`real_host`のマーカーがない試験では拒否される（試験が起動した子プロセス内の操作は止めない）。
  起動したプロセスの走査は`isolation.py`の`own_process_tree`で自分の子孫に限り、ホスト全体の走査や実インストーラーの起動が契約の試験だけにマーカーを付ける。
- pytestの外の単発スクリプトで公開コマンドを呼ぶ検証（フック入力の再生など）は、保存先を個別に差し替えず、`isolation.py`の`isolated_development_state(root)`の区間内で呼ぶ。
- 子プロセスは、`env`を渡さなければ隔離を継承するため、渡さずに起動する。
  ホストの状態自体を検証するテストだけが`host_environ()`で`env`を作る。
  `env`を渡せない形態では`restore_host_environment(monkeypatch)`で対象の設定と状態を別の一時ディレクトリへ退避する。
  どちらの形態のテストも、`common-checks.yaml`の対象ジョブと同じランチャー経由でも実行する。
  miseのランタイムの解決は`uv run --frozen python scripts/run_mise_runtime_tests.py <ランタイム名> -- <pytest引数>`で確かめる。
- パッケージを取得して実行する外部ツール（pnpmの`dlx`、corepackなど）のテストは、`isolation.py`の`share_package_caches`で取得物のキャッシュの保存先だけをホストと共有する。
- コンテナーのCIに無いコマンド（`pwsh`・`make`・`vim`・`tmux`など）か一般ユーザーの権限（名前空間の作成を含む）が要り、`skip`になりうる試験には、`pytest.mark.linux_vm`を付ける。
  付けた試験は`test-linux`が動かし、どのジョブでも動かない試験は`skip-check`が失敗にする。
  `skip-check`は同じ名前の試験の結果をジョブの間で比べるため、OSで値が変わるパラメーターには同じ`ids`を付ける。
- `scripts/`配下はテストから直接インポートできる。
  インポート対象はアンダースコア区切りで名付け、shebangを持つものには実行権限を付ける。

## 変更範囲の検証の値

`agent-basics:check-execution/SKILL.md`「直接影響範囲の類型」で対象を選び、手元では変更と直接影響を検証して、網羅はCI（レーンでは統合候補のCI）に任せる（上限は同書「ローカルとCIの分担」）。
前提と再検証は`docs/development/audit-records-project-verification.md`の「.claude/skills/develop-dotfiles/references/verification.md：変更範囲の検証の値：2026年10月4日」にある。
実行コマンド、run_idと終了コード、対象と利用側、未実施理由を対応付けて`agent-basics:check-execution/SKILL.md`「合否の判定」で確かめ、記録は`agent-toolkit:report-to-user/SKILL.md`「検証結果と実行記録」に従う。

- 横断テストは、最初の`--review-static`が全件実行する。
  指摘を直した後の`--review-static`は、変えた試験だけを実行する。
  直しが壊しうる横断テストは、名前を指定して実行する。
  全件だけを動かし直す時は`uv run --frozen pyfltr fast --commands=pytest`（対象を渡さず、リポジトリルートで1回）で実行する。
  同じパッケージの複数のモジュールから呼び出し元などを列挙する試験は、名前でも横断テストとしても選ばれないため、列挙の範囲が変われば加える。
- コミットフックは、変更ファイルの整形・軽量なlint・textlint・行数上限と、鍵やトークンの混入だけを確かめる。
  鍵やトークンの誤検出は、その行へ`gitleaks:allow`のコメントを付けて通す。
  Rustの`cargo fmt --check`と`cargo clippy`は対象クレートで手動実行するか、CIの`rust-lint`で確かめる。
- 共有契約（`_common/`配下、通知の`source`や`kind`、`atk`のサブコマンド登録・終了コード・標準出力・標準エラー、2つ以上のサブコマンドが呼ぶ共通処理、`agents_server`のMCPツールと`atk agents`の公開レスポンス）を変えたら、渡す前に利用側も追従させる。
  変えた関数名、旧い値の比較（`returncode == 3`など）、旧い値を返す条件を作る入力を`git grep`で試験と呼び出し側の全体から探す。
  パッケージ外の呼び出し元（`agent-toolkit/skills/*/scripts/`、`agent-toolkit/`直下、`pytools/`、`scripts/`、`libexec/`、リポジトリ直下の結合テスト）も含める。
  `atk`などのコマンド名だけで子プロセスを起動する試験は、`統合時の検証`に選ばれない。
- 通知・復旧案内・目的文の文言を変えたら、生成関数名と旧文言の両方で、別ファイルのmockと期待値も探す。
- 参照コメントの撤去では、それだけが監査見出しを契約へ結び付けていないかを調べ、唯一なら接続を保つ。

次の変更は、変更名から試験が選ばれないため、右の試験を足す。

| 変えたもの | 足す試験 |
| --- | --- |
| 主要な流れの持ち主のファイル | `scripts/golden_paths.json`の`tests`（node IDはルートからの相対なので、ルートをcwdにする） |
| `agent-toolkit/skills/`の`process-wi`・`process-loop`・`exec-review`・`delegate`と、それが呼ぶ実装（`_atk/`の`lane*.py`と`wi/`、`_agents_server/`） | `agent-toolkit/agent_toolkit/_atk/process_flow_*e2e_test.py`と`agent-toolkit/agent_toolkit/_agents_server/delegation_flow_e2e_test.py` |
| 役割の新設 | `scripts/sync_generated_files_test.py` |
| `atk agents start`の公開入力の受理条件 | `agent-toolkit/agent_toolkit/_agents_server/`の試験を変更した引数名や検証関数名で検索し、直接影響する試験のファイルかnode IDを指定する |
| `_agents_server/`の`codex_*.py`のうち接続先・利用上限・`thread/resume`の処理と、`_common/quota_failure.py`のCodexの判定 | `agent-toolkit/agent_toolkit/_agents_server/codex_usage_limit_integration_test.py`（CIでは動かない。`codex`のあるLinuxで実行し、スキップを成功とみなさない） |
| 会話・委譲の環境変数入力 | `agent-toolkit/session_environment_invariant_test.py` |
| `_atk/serve/static/`のJavaScriptと`index.html`、`_testing/serve_support.py` | `agent-toolkit/agent_toolkit/_atk/serve/`の試験を変更したファイル名・関数名・要素のIDで検索し、直接影響する試験のnode IDを指定する。`_atk/serve/static/`か`browser_*_test.py`を変えたレーンは、`atk lane submit`の前に`.claude/skills/develop-dotfiles/references/browser.md`「レーンのブラウザー受入」も行う |
| serveのAPIの辞書の項目 | 辞書全体を完全一致で比べる試験（`_atk/serve/`の`assets_test.py`、`assets_detail_test.py`、`cli_detail_test.py`など） |
| `.github/workflows/`のジョブ名・ステップ名やpytestの対象指定 | `ci_workflow_test.py`、`ci_workflow_ownership_test.py`、`ci_workflow_windows_test.py`、`scripts/ci_result_test.py`（結果の再利用が読む名前と判定）、`scripts/interleaving_checks_test.py` |
| `agent-toolkit/hooks/hooks.json`・`hooks.codex.json`の登録、`hook.py`と各イベント処理が読むモジュール | `agent-toolkit/agent_toolkit/hook_test.py`（フック設定を新たに読む処理では、その処理を実行する試験のフィクスチャも） |
| 共有のGit処理 | `libexec/update_dotfiles.py`・`update_dotfiles_stash.py`の試験 |
| 配布パッケージのバージョンの指定（`agent-toolkit/.mcp.json`と生成物、直下の`pyproject.toml`と`agent-toolkit/scripts/launch.py`の`dependencies`、`.chezmoi-source/`の導入・更新処理が渡す値） | `uv run --frozen pytest -v -p no:cacheprovider install_sh_test.py`。直下の`dependencies`か`override-dependencies`なら、`docs/development/development.md`「依存のバージョン指定を変えるときの検証」の`uvx`による解決も |
| 配布名とインポート名が違う依存 | `scripts/check_script_imports.py`の`_DEPENDENCY_IMPORT_NAMES`へ対応を加え、`pyfltr run --commands=check-script-imports` |
| Function hooksモジュール（`agent-toolkit/hooks/`の`*.ts`・`*.tsx`） | `claude plugin test <worktree>/agent-toolkit`と、変更パスを渡した`pyfltr run`の`function-hooks-types`（CIは生成型を用意しない。成功の条件は`.claude/skills/develop-dotfiles/references/verification-publishing.md`「公開前チェックとCIだけが実行するチェック」の手順2。一時設定と型はコミットしない） |
| CIのコンテナージョブで`uv sync`が読む入力（`.python-version`、`common-checks.yaml`・`python-lint.yaml`の`UV_PYTHON`、`.github/actions/prepare-python-check/action.yml`の「ネイティブ依存インストール」ステップ、直下の`uv.lock`、`pyproject.toml`の依存の宣言・`[tool.uv]`） | `make ci-deps-check`（ロックだけの更新を含む。Dockerが必要で、1バージョンあたり約1分） |
| Windowsの実装・フィクスチャで、Linuxで同じ境界を観測できないもの | `.claude/skills/develop-dotfiles/references/verification-publishing.md`「Windowsだけで動く変更」 |

`make ci-deps-check`の根拠は、前提と同じ資料の「.claude/skills/develop-dotfiles/references/verification.md：変更範囲の検証の値：2026年10月18日」にある。

### pytest分割の所要記録更新

所要の記録は、`agent-toolkit/agent_toolkit/_testing/`に用途の違う3つがある。

- `test_file_seconds.json`: 試験ファイルごとの所要。
  CIの分割（toolkit、直下、ブラウザーE2E、Windows）が、試験ファイルを配るために使う。
- `test_durations.json`: 1秒以上の試験ごとの所要。
  手元で少数の試験を指定した実行が、共有枠を待たずに動かせる短さかの判定（`.claude/skills/develop-dotfiles/references/verification-execution.md`「短い検証を共有枠の外で進める」）だけに使う。
- `test_long_seconds.json`: 5秒以上の試験ごとの所要（OS別）。
  ワーカーが並んで動く実行で、長い試験を先に始める並べ替えに使う。

CIの所要を調べるか縮める作業の始めに、その担当が、直近の成功runから作り直す。
記録にない試験は0.5秒とみなして配るため、記録が古いと、最も長い分割が平均より1〜4割長くなる（2026年12月26日の計測）。
全件を実行した同じ成功run（統合候補のプッシュなど）から、名前が`pytest-*-junit-*`・`browser-e2e-junit-*`・`perf-work-linux`の記録をすべて`gh run download`で取得する。
分割の偏りは`test_file_seconds.json`だけで直るが、3つの記録の時点をそろえるため、本書「pytest分割の計測例」で全部を作り直してコミットする。
最長の分割と平均の比を更新前後で比べ、試験集合が同じコミットの収集集合と一致し分割間で重ならないことを確かめる。

## pytest分割の計測例

```bash
uv run --no-project python scripts/update_test_durations.py pytest-*-junit-*/*.xml browser-e2e-junit-*/*.xml \
  --files-output agent-toolkit/agent_toolkit/_testing/test_file_seconds.json
uv run --no-project python scripts/update_test_durations.py pytest-toolkit-junit-*/*.xml browser-e2e-junit-*/*.xml \
  --output agent-toolkit/agent_toolkit/_testing/test_durations.json
uv run --no-project python scripts/update_test_durations.py pytest-*-junit-*/*.xml browser-e2e-junit-*/*.xml perf-work-linux/*.xml \
  --long-output agent-toolkit/agent_toolkit/_testing/test_long_seconds.json
```
