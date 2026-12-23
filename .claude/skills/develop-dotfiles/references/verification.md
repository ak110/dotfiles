# dotfilesの検証方式と計測例

守る結果: 変更の影響を受ける操作から過不足なく試験を選び、実環境データを汚染せずに検証する。

## テスト配置

テストの要否は`agent-basics:testing-standards/SKILL.md`、期待値の出所と検証単位は同書「検証単位の選定」に従う。

- テストは対象の近くに置く。
  Pythonモジュールの単体テストは同じディレクトリの`<name>_test.py`、実物を読むテストは対象と同じか最も近い上位のディレクトリに置き、離れた配置の理由はcommit本文に残す。
- 複数の領域にまたがる不変条件のテスト（横断テスト）は`*_invariant_test.py`として動作テストと分ける。
- 共通ヘルパーは`pytools/_internal/_test_helpers.py`、直下の`_test_helpers.py`、`scripts/_scripts_test_helpers.py`に置き、モジュール名を重ねない。
  `agent-toolkit/`のテストは`pytools/_internal/`を参照しない。
  配布境界の依存混入を防ぐため、共通処理は`.claude/skills/agent-toolkit-edit/references/implementation.md`「agent_toolkitパッケージの配置と層」の`_testing`パッケージに置く。
- 隔離は`agent-toolkit/agent_toolkit/_testing/isolation.py`の共通の仕組みだけを使う。
  ホーム・設定・保存先はテストごとの一時ディレクトリを指すため、保存先の解決関数（`state_dir`など）の差し替えや`HOME`・XDG・`AGENT_TOOLKIT_PRIVATE_NOTES`の再設定は行わない（試験が用意した場所を入力として渡すときを除く）。
  裏の処理（private-notesの同期、掃引、利用枠の取り直し）は既定で止まっており、観測する試験だけが同モジュールの`allow_owned_background_sync`・`allow_automatic_sweep`・`allow_usage_refresh`で許可する。
- 実際のGit操作を伴うテストは、状態をテスト自身の一時リポジトリに作ってすべてのGitコマンドで対象を明示し（`_testing/git_repository.py`）、cwdは実行元リポジトリのルートのまま保つ。
  再検証は`docs/development/audit-records-project-verification.md`「develop-dotfiles：Git動作テストの状態準備：2026年10月9日」にある。
- 実OSのプロセス走査、実インストーラー、SSH、ループバック以外への接続は、`real_host`のmarkerがない試験では拒否される（試験が起動した子プロセス内の操作は止めない）。
  起動したプロセスの走査は`isolation.py`の`own_process_tree`で自分の子孫に限り、ホスト全体の走査や実インストーラーの起動が契約の試験だけにmarkerを付ける。
- pytestの外の単発スクリプトで公開コマンドを呼ぶ検証（hook入力の再生など）は、保存先を個別に差し替えず、`isolation.py`の`isolated_development_state(root)`の区間内で呼ぶ。
- 子プロセスは既定で隔離を継承するため、`env`を渡さずに起動する。
  ホストの状態自体を検証するテストだけが`host_environ()`で`env`を作り、渡せない形態では`restore_host_environment(monkeypatch)`で対象の設定と状態を別の一時ディレクトリへ退避し、`ci.yaml`の対象ジョブと同じランチャー経由でも実行する。
  miseのランタイムの解決は`uv run --frozen python scripts/run_mise_runtime_tests.py <runtime名> -- <pytest引数>`で確かめる。
- パッケージを取得して実行する外部ツール（pnpmの`dlx`、corepackなど）のテストは、`isolation.py`の`share_package_caches`で取得物のキャッシュの保存先だけをホストと共有する。
- `scripts/`配下はテストから直接importできる。
  import対象はアンダースコア区切りで名付け、shebangを持つものには実行権限を付ける。

## 変更範囲の検証の値

`agent-basics:check-execution/references/verification-scope.md`「直接影響範囲の類型」で対象を選び、ローカルで実行する範囲の上限は`agent-basics:check-execution/SKILL.md`「ローカルとCIの分担」に従う。
手元は変更と直接影響を検証し、網羅はCIに任せる。
前提は`docs/development/audit-records-project-verification.md`の「.claude/skills/develop-dotfiles/references/verification.md：変更範囲の検証の値：2026年10月4日」にある。
再検証は同資料の「.claude/skills/develop-dotfiles/references/verification.md：変更範囲の検証の値：2026年10月18日」にある。
変更名から選ばれない試験もあるため、特定した試験を引数へ明記する。
実行コマンド、run_idと終了コード、対象と利用側、未実施理由を対応付けて`agent-basics:check-execution/SKILL.md`「合否の判定」で確かめ、記録は`agent-toolkit:report-to-user/SKILL.md`「検証結果と実行記録」に従う。

- 横断テスト: 通常の`pyfltr`実行に`pytest-always-targets`で加わり、横断テストだけなら`uv run --frozen pyfltr fast --commands=pytest`（対象を渡さず、リポジトリルートで1回）で実行する。
  レーンとimplementでは`.claude/skills/develop-dotfiles/references/verification-execution.md`「実行の記録と検証範囲」の手順6の`--review-static`が全件実行するため選び直さない。
  同じパッケージ内の複数のモジュールから呼び出し元などを列挙する試験は名前で選ばれないため、列挙範囲が変われば含める。
- コミットフックはステージ済みファイルの整形・軽量なlint・構文チェック・秘密鍵検出に加え、変更ファイルのtextlint・行数上限（file-lines）と、変更に当たる形式検証の記録を照合する。
  pytestとリポジトリ全体の検査は変更範囲の`pyfltr run`とCIが担う。
  Rustの`cargo fmt --check`と`cargo clippy`は対象クレートで手動実行するか、CIの`rust-lint`で確かめる。
- 重要経路の一覧（`scripts/golden_paths.json`）の`tests`はルートからの相対のnode IDのため、ルートをcwdにして実行する。
- 手順を通す試験は`agent-toolkit/agent_toolkit/_atk/process_flow_*e2e_test.py`と`agent-toolkit/agent_toolkit/_agents_server/delegation_flow_e2e_test.py`である。
  `agent-toolkit/skills/`の`process-wi`・`process-loop`・`exec-review`・`delegate`を変えたら含める。
  それが呼ぶ次の実装も同じ。
  `agent-toolkit/agent_toolkit/_atk/`の`lane*.py`と`wi/`、`agent-toolkit/agent_toolkit/_agents_server/`である。
  `agent-toolkit/skills/atk-mode/scripts/`の`check_selection*.py`・`selection_*.py`も含む。
- 役割の新設では`scripts/sync_generated_files_test.py`、`start`の公開入力の受理条件の変更では`agent-toolkit/agent_toolkit/_agents_server`全体を含める。
  会話・委譲の環境変数入力の追加では`agent-toolkit/session_environment_invariant_test.py`を含める。
- WI画面のアセットと擬似DOM: `_atk/serve/static/`の`common.js`、`wi.js`、`wi_*.js`、`index.html`と`_testing/serve_support.py`を変えたら、次を実行する。
  `uv run --frozen pytest -p no:cacheprovider agent-toolkit/agent_toolkit/_atk/serve`
  画面試験（`-m browser`）はこの実行に入らない。
  統合時検証では`_atk/serve/static/`変更時に対応する`browser_*_test.py`を自動実行する。
  選定は`.claude/skills/develop-dotfiles/references/verification-integration.md`「統合時の検証の実装と観測」にある。
  `_atk/serve/static/`か`browser_*_test.py`を変えたレーンは、統合準備の報告の前に`.claude/skills/develop-dotfiles/references/browser.md`「レーンのブラウザー受入」を行う。
- 期待値を持つテスト: `agent-toolkit/agent_toolkit/_hooks/`のエンドユーザー向け通知を変えたら各hookの`<hook名>_test.py`を実行し、通知や復旧案内の撤去では生成関数名と旧文言の両方で別ファイルのmockと期待値も探す。
  serveのAPIの辞書へ項目を足す変更では辞書全体を完全一致で比べるテスト（`agent-toolkit/agent_toolkit/_atk/serve/assets_test.py`、`assets_detail_test.py`、`cli_detail_test.py`など）を含める。
  hooks設定を新たに読む処理ではその処理を実行するテストのfixture、目的文や説明文の変更では旧文言を期待値に持つテスト（`agent-toolkit/agent_toolkit/_atk/agy_launch_test.py`など）を含める。
  参照コメントの撤去では、それだけが監査見出しを契約へ結び付けていないかを調べ、唯一なら接続を保ち、監査の限定テストで確かめる。
- 別の構文で定義を読むテストは`pyfltr fast`の対象外のため個別に指定する。
  `.github/workflows/`のジョブ名・ステップ名やpytestの対象指定の変更では`ci_workflow_test.py`、`ci_workflow_ownership_test.py`、`ci_workflow_windows_test.py`を含める。
  `agent-toolkit/hooks/hooks.json`・`hooks.codex.json`の登録内容を変えたら、`agent-toolkit/agent_toolkit/hook_test.py`を含める。
  `agent-toolkit/agent_toolkit/hook.py`と各イベント処理が読むモジュールの変更でも同じ。
- 共有契約の対象は`_common/`配下、`_hooks/`の通知の生成元で使う`source`や`kind`、`atk.py`のサブコマンド登録、2つ以上の`atk`サブコマンドが呼ぶ共通処理、`atk`のサブコマンドの終了コード・標準出力・標準エラーの約束である。
  `agents_server`のMCPツールと`atk agents wait`の公開レスポンスの項目も含み、コメントと空白だけの変更は除く。
  同じ契約を読む試験と呼び出し側（公開レスポンスならMCP層・CLIの待機処理・自動再開の後処理）は配置によらず追跡する。
  `atk`などのコマンド名だけで子プロセスを起動する参照からは統合時検証に選ばれない（同じ試験がモジュールをimportしていれば、そのimportで選ばれる）。
  約束を変えたら、変えた関数名、旧い値の比較（`returncode == 3`など）、旧い値を返す条件を作る入力（読む状態ファイルのパスや値、差し込む関数名）を`git grep`で試験（`*_test.py`）と呼び出し側の全体から探し、統合準備の前に追従させる。
- パッケージ外の呼び出し元も含める（`agent-toolkit/skills/*/scripts/`、`agent-toolkit/`直下のスクリプトとテスト、`pytools/`、`scripts/`、`libexec/`、リポジトリ直下の結合テストと、将来の別の配置）。
  共有のGit処理では`libexec/update_dotfiles.py`・`update_dotfiles_stash.py`とそのテストも追跡する。
- 配布パッケージのバージョンの指定を変えたら、post-applyの`uv tool install`を実際に確かめる`uv run --frozen pytest -v -p no:cacheprovider install_sh_test.py`を含める。
  指定は`agent-toolkit/.mcp.json`と生成物、直下の`pyproject.toml`と`agent-toolkit/scripts/launch.py`の`dependencies`、`.chezmoi-source/`の導入・更新処理が渡す値である。
  直下の`pyproject.toml`の`dependencies`か`override-dependencies`を変えたら、`docs/development/development.md`「依存のバージョン指定を変えるときの検証」の`uvx`による配布時の解決も確かめる。
  配布名から既定で導かれるimport名と実際のimport名が違う依存は、`scripts/check_script_imports.py`の`_DEPENDENCY_IMPORT_NAMES`へ対応を加え、`pyfltr run --commands=check-script-imports`で確かめる。
- Function hooksモジュール（`agent-toolkit/hooks/`の`*.ts`・`*.tsx`）: 変更パスを渡した`pyfltr run`で`function-hooks-types`を実行する。
  CIは生成型を用意しない。
  検査はPATH上の`claude`と同じバージョンの`plugin-authoring`の型を一時領域から自動で探し、見つからないときは出力が実行中のセッションのバージョンに応じた次の操作と、使える別バージョンの型のパスを示す（一時設定と型はcommitしない）。
  使用したすべての型が同じバージョンだと確かめられない成功は暫定とする。
  `.claude/skills/develop-dotfiles/references/verification-publishing.md`「push前のチェックとCIだけが実行するチェック」の手順2のとおり確かめ直す。
  モジュールのテストは`claude plugin test <worktree>/agent-toolkit`（引数はプラグインのルート）で実行する。
- CIのコンテナージョブで`uv sync`が読む入力を変えたら、`make ci-deps-check`を実行する。
  入力は`.python-version`、`ci.yaml`のmatrixのPythonのバージョンと「ネイティブ依存インストール」ステップ、直下の`uv.lock`と`pyproject.toml`の依存の宣言・`[tool.uv]`で、lockだけの更新を含む。
  Dockerが必要で、1バージョンあたり約1分かかる。
- Windowsの実装・fixtureを変え、Linuxで同じ境界を観測できない場合は手順4へ進む。
  参照先は`.claude/skills/develop-dotfiles/references/verification-publishing.md`「push前のチェックとCIだけが実行するチェック」にある。

### pytest分割の所要記録更新

所要の記録は、`agent-toolkit/agent_toolkit/_testing/`に用途の違う2つがある。

- `test_file_seconds.json`: 試験ファイルごとの所要。
  CIの分割（toolkit、直下、ブラウザーE2E、Windows）が、試験ファイルを配るために使う。
- `test_durations.json`: 1秒以上の試験ごとの所要。
  手元で少数の試験を指定した実行が、共有枠を待たずに動かせる短さかの判定（`.claude/skills/develop-dotfiles/references/verification-execution.md`「短い検証を共有枠の外で進める」）だけに使う。
  分割には影響しない。

偏りがあれば、全件を実行した同じ成功run（統合候補のpushなど）から、名前が`pytest-*-junit-*`と`browser-e2e-junit-*`のJUnit XMLをすべて`gh run download`で取得する。
分割の偏りは`test_file_seconds.json`だけで直るが、2つの記録の時点をそろえるため、本書「pytest分割の計測例」で両方を作り直してcommitする。
最長の分割と平均の比を更新前後で比べ、試験集合が同じcommitの収集集合と一致し分割間で重ならないことを確かめる。

## pytest分割の計測例

```bash
uv run --no-project python scripts/update_test_durations.py pytest-*-junit-*/*.xml browser-e2e-junit-*/*.xml \
  --files-output agent-toolkit/agent_toolkit/_testing/test_file_seconds.json
uv run --no-project python scripts/update_test_durations.py pytest-toolkit-junit-*/*.xml browser-e2e-junit-*/*.xml \
  --output agent-toolkit/agent_toolkit/_testing/test_durations.json
```
