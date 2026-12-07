# dotfilesの検証

dotfilesで検証する担当は、変更したファイルと、変更が壊しうると分かっている試験を手元で実行する。
これにより、分かっている破損を早く直し、網羅は統合時と`develop`のCI全体に任せる。
テストを書く時は「テスト配置」、実装・統合時に対象を選ぶ時は「変更範囲の検証の値」を使う。
統合の最終検証と公開前の検証は`.claude/skills/develop-dotfiles/references/verification-publishing.md`にある。
コマンド、枠の扱い、所要の判定は `.claude/skills/develop-dotfiles/references/verification-execution.md` にある。
共通の対象選定と再利用は `agent-basics:check-execution`、工程での検証は `agent-toolkit:verify-changes/SKILL.md` に従う。

## 統合と公開の値

統合の流れは `agent-toolkit:process-wi/references/integration.md`と `agent-toolkit:delegate/roles/lane-integration.subagent.md`「複数レーンの集約」 に従う。
ローカルとCIの分担は `agent-basics:check-execution/references/verification-scope.md`「ローカルとCIの分担」に従う。

| プロジェクト差分 | dotfilesの値 |
| --- | --- |
| 検証コマンド | `.claude/skills/develop-dotfiles/references/verification-execution.md`「検証コマンドの実行」の変更パスと直接の利用側を指定したpyfltr |
| 統合の検証 | `atk lane integrate`が変更ファイルのlintと、変更したモジュールを直接importする試験を実行する（`.claude/skills/develop-dotfiles/references/verification-publishing.md`「統合の最終検証」） |
| CIの所要時間 | `.claude/skills/develop-dotfiles/references/verification-execution.md`「テストとCIの所要基準」の10分の改善判断値 |
| リリース方式 | 通常のdevelopへのpushと全体CI、`release-dotfiles`によるCI成功済みPRのmasterへのマージ |
| まとめる上限 | 共通の既定値を使う |

## テスト配置

テストの要否は`agent-basics:testing-standards/references/testing.md`、期待値の出所と検証単位は`agent-basics:testing-standards/references/testing-design.md`に従う。
本節は配置と隔離の決まりを持つ。

- テストは対象の近くに置く。
  Pythonモジュールの単体テストは同じディレクトリの`<name>_test.py`とし、文書・設定・スクリプトの実物を読むテストは、そのファイルと同じディレクトリか、対象群を包含する最も近い上位ディレクトリに置く。
  fixtureで入力を組み立てて実装を呼ぶテストも実装の近くに置き、離れた場所に置く場合は置ける最も近い場所を選んで理由が配置から分からない場合はcommit本文に残す。
- 複数の領域にまたがる既存成果物の不変条件を検証するテスト（横断テスト）は`*_invariant_test.py`と名付け、通常の動作テストと別のファイルにする。
  `pyproject.toml`の`pytest-fast-targets`は手動の`pyfltr fast --commands=pytest`で使う。
  `pytest-always-targets`は、pytestを含む通常の`pyfltr`実行にも横断テストを加える。
- 共通ヘルパーは、`pytools/`配下では`pytools/_internal/_test_helpers.py`、リポジトリ直下では`_test_helpers.py`、`scripts/`配下では`scripts/_scripts_test_helpers.py`に置く。
  リポジトリ直下と`scripts/`はどちらも`sys.path`に入るため、モジュール名を重ねない。
  `agent-toolkit/`のテストは配布物の独立のため`pytools/_internal/`を参照せず、共通処理は`.claude/skills/agent-toolkit-edit/references/implementation.md`「agent_toolkitパッケージの配置と層」のテスト専用パッケージに置く。
- 各テストは`agent-toolkit/agent_toolkit/_testing/isolation.py`の隔離の下で動き、ホームと設定ディレクトリはテストごとの一時ディレクトリを指す。
  隔離はこの共通の仕組みだけを使い、試験ごとに保存先の解決関数（`state_dir`など）を差し替えたり、`HOME`・XDG・`AGENT_TOOLKIT_PRIVATE_NOTES`を設定し直したりしない。
  agent-toolkit自身の保存先はテストごとの一時ディレクトリへ解決され、実ユーザーの位置への解決は拒否される（`_common/storage_locations.py`）。
  試験が用意した場所を入力として渡す時だけ、その指定を書く。
  実際のGit操作を伴うテストは、履歴、タグ、ブランチ、作業ツリーの状態をテスト自身の一時リポジトリに作り、全てのGitコマンドで対象リポジトリを明示する（`_testing/git_repository.py`の`init_repository`、`commit_all`、`run_git`を使える）。
  実行元リポジトリの不変条件を検証するテストがあるため、cwdは実行元リポジトリのルートのまま保つ。
  再検証手順は`docs/development/audit-records-project-verification.md`「develop-dotfiles：Git動作テストの状態準備：2026年10月9日」を参照する。
- 設定やキューの読み取りで予約される裏の処理（private-notesの同期、掃引、利用枠の取り直し）は共通の隔離が止める。
  それらを観測する試験だけが、同モジュールの`allow_owned_background_sync`・`allow_automatic_sweep`・`allow_usage_refresh`で起動を許す。
- 実OSのプロセス走査（`psutil.process_iter`・`psutil.pids`、`/proc`そのものの一覧、`ps`・`pgrep`・`pidof`・`tasklist`の子プロセス）、実インストーラー、SSH、ループバック以外への接続は、`real_host`のmarkerが無い試験では拒否される。
  試験が起動したプロセスを走査で確かめる試験は、同モジュールの`own_process_tree`で走査を自分の子孫へ限る。
  切り離したデーモンを探すなどホスト全体の走査や、実インストーラーの起動が契約の試験だけにmarkerを付ける（通常の実行に含まれる）。
  拒否の対象は試験のプロセス内の呼び出しだけで、試験が起動した子プロセスの中の操作は止めない。
- pytestの外の単発スクリプトで公開コマンドを呼ぶ検証（hook入力の再生など）は、同モジュールの`isolated_development_state(root)`の区間内で呼ぶ。
  保存先を持つモジュールを個別に差し替えると、差し替えていないモジュールが実運用の保存先へ書き込む。
- 子プロセスは既定で隔離を継承するため、`env`を渡さずに起動する（判断の基準は同モジュールの`apply_development_state_isolation`の説明）。
  ホストの状態自体を検証するテストだけが、同モジュールの`host_environ()`で子プロセスの`env`を作る。
  子プロセスへ環境変数を渡せない形態では、`restore_host_environment(monkeypatch)`でHOME・設定ディレクトリ・PATHを隔離前へ戻し、テスト対象の設定と状態は別の一時ディレクトリへ退避する。
  検証では`.github/workflows/ci.yaml`の対象ジョブと同じランチャー経由でも実行し、修正前の失敗と比べて環境変数の設定の不足を検出できることを確かめる。
  `uv run --frozen python scripts/run_mise_runtime_tests.py node -- agent-toolkit/agent_toolkit/_hooks/message_format_test.py`のようにruntime名と`--`以降のpytest引数を渡すと、miseのshimを先頭に置いてランタイムの解決を確かめてからpytestを起動する。
  `-v -n 0 -p no:cacheprovider`を自動で付けてpytestの終了コードを返し、miseの照会やshimの解決に失敗すると終了コード2で止まる。
- パッケージを取得して実行する外部ツール（pnpmの`dlx`、corepackなど）のテストは、同モジュールの`share_package_caches`で取得物のキャッシュの保存先だけをホストと共有する。
- `scripts/`配下はpytestのprependモードで`sys.path`に入り、テストから直接importできる。
  import対象のスクリプトはアンダースコア区切りで名付け、shebangを持つスクリプトには実行権限を付ける。
  別ディレクトリのスクリプトを裸のモジュール名でimportする形は`test_import_resolution_invariant_test.py`が検出し、直し方は診断文にある。

## 変更範囲の検証の値

対象は`agent-basics:check-execution/references/verification-scope.md`の「直接影響範囲の類型」で選び、ローカルで実行する範囲の上限は同じ資料の「ローカルとCIの分担」に従う。
本リポジトリで選ぶ対象の値は次のとおりで、変更ファイル名から自動で選ばれないテストも多いため、特定したテストファイルを引数へ明記する。

- 横断テスト: 全量を確認する`pyfltr`の実行には`pytest-always-targets`で横断テストが加わり、`agent-toolkit/`を含むリポジトリ全体を直下の仮想環境で1回に実行する。
  保存した出力のpytestの終了状態と収集件数を確かめて、横断テストの結果に充てる。
  横断テストだけを実行する形は`uv run --frozen pyfltr fast --commands=pytest`（対象を渡さず、リポジトリルートで1回）である。
  レーンの限定実行は、`.claude/skills/develop-dotfiles/references/verification-execution.md`「検証コマンドの実行」の条件に従い、変更が直接影響する横断テストを指定する。
  同じパッケージ内の複数のモジュールから呼び出し元などを列挙する試験は、列挙範囲に変更があれば横断テストとして選ぶ。
  そのために通常の動作試験をパッケージごと一律に追加する必要はない。
  直接pytestで切り分ける場合も、同じ影響範囲のテストを指定する。
  前提条件と再検証の手順は`docs/development/audit-records-project-verification.md`に記載されている。
  該当節は「.claude/skills/develop-dotfiles/references/verification.md：変更範囲の検証の値：2026年10月4日」である。
- コミットフックはステージ済みファイルに対し、整形し、軽量なlint、構文チェック、秘密鍵検出を実行する。
  pytestとリポジトリ全体を調べる検査は変更範囲の`pyfltr run`とCIで実行する。
  Rustの`cargo fmt --check`と`cargo clippy`は対象クレートで手動実行するか、CIの`rust-lint`で確認する。
- 手順を通す試験: 手順書か、それが呼ぶ実装を変えたら、手順を通す試験を含める。
  試験は`agent-toolkit/agent_toolkit/_atk/process_flow_*e2e_test.py`と`agent-toolkit/agent_toolkit/_agents_server/delegation_flow_e2e_test.py`である。
  手順書は`agent-toolkit/skills/`の`process-wi`・`process-loop`・`exec-review`・`delegate`である。
  呼ばれる実装は、`agent-toolkit/agent_toolkit/_atk/`の`lane*.py`と`wi/`、`agent-toolkit/agent_toolkit/_agents_server/`である。
  `agent-toolkit/skills/atk-mode/scripts/`の選定のスクリプト（`check_selection*.py`・`selection_*.py`）も含む。
- 役割の新設では役割一覧を走査する`scripts/sync_generated_files_test.py`、`start`の公開入力の受理条件の変更では`agent-toolkit/agent_toolkit/_agents_server`全体を対象にする。
- 会話・委譲の環境変数入力を足す時は、`_testing/isolation.py`の共通隔離との対応を`agent-toolkit/session_environment_invariant_test.py`で確かめる。
- WI画面のアセットと擬似DOM: `_atk/serve/static/`の`common.js`、`wi.js`、`wi_*.js`、`index.html`と`_testing/serve_support.py`を変えたら、serveモジュール全体を実行する。
  形は`uv run --frozen pytest -p no:cacheprovider agent-toolkit/agent_toolkit/_atk/serve`である（`static/`の他のアセットは通常の類型で選ぶ）。
- 期待値を持つテスト: `agent-toolkit/agent_toolkit/_hooks/`のエンドユーザー向け通知を変えたら、各hookの`<hook名>_test.py`を実行し、通知や復旧案内の撤去では生成関数名と旧文言の両方で別ファイルのmockと期待値も探す。
  serveのAPIの辞書へ項目を足す変更では、辞書全体を完全一致で比べるテスト（`agent-toolkit/agent_toolkit/_atk/serve/assets_test.py`、`assets_detail_test.py`、`cli_detail_test.py`など）を含める。
  hooks設定を新たに読む処理では、その処理を実行するテストのfixtureを含める。
  目的文や説明文の変更では、旧文言を期待値に持つテスト（`agent-toolkit/agent_toolkit/_atk/agy_launch_test.py`など）を含める。
  参照コメントの撤去では、そのコメントだけが監査見出しを現行の契約へ結び付けていないかを調べ、監査の限定テストを加える。
- 別の構文で定義を読むテストは`pyfltr fast`の対象外のため個別に指定する。
  `.github/workflows/`のジョブ名・ステップ名やpytestの対象指定の変更では`ci_workflow_test.py`、`ci_workflow_ownership_test.py`、`ci_workflow_windows_test.py`を含める。
  `agent-toolkit/hooks/hooks.json`・`hooks.codex.json`の登録内容、`agent-toolkit/agent_toolkit/hook.py`や各イベント処理が読むモジュールを変えたら`agent-toolkit/agent_toolkit/hook_test.py`を含める。
- 共有契約の対象は`_common/`配下、`_hooks/`の通知の生成元で使う`source`や`kind`、`atk.py`のサブコマンド登録、2つ以上の`atk`サブコマンドが呼ぶ共通処理や出力契約である。
  `agents_server`のMCPツールと`atk agents wait`の公開レスポンスの項目も含み、コメントと空白だけの変更は除く。
  公開レスポンスの変更では、同じレスポンスを読むMCP層・CLIの待機処理・自動再開の後処理の各テストを配置によらず追跡する。
- パッケージ外の呼び出し元: 既存の配置は`agent-toolkit/skills/*/scripts/`、`agent-toolkit/`直下のスクリプトとテスト、`pytools/`、`scripts/`、`libexec/`、リポジトリ直下の結合テストであり、将来の別の配置の利用側も同じ基準で含める。
  共有のGit処理では`libexec/update_dotfiles.py`・`update_dotfiles_stash.py`とそのテストも追跡する。
- 配布パッケージのバージョンの指定を変えたら`uv run --frozen pytest -v -p no:cacheprovider install_sh_test.py`を含める。
  対象は`agent-toolkit/.mcp.json`（生成される`mcp.json`と`.mcp.codex.json`を含む）、依存の宣言、`.chezmoi-source/`の導入・更新処理が渡すバージョンの指定である。
  依存の宣言は、リポジトリ直下の`pyproject.toml`と`agent-toolkit/scripts/launch.py`のインラインメタデータの`dependencies`を指す。
  このテストは隔離したHOMEで実際のuvを動かし、post-applyの`uv tool install`を確かめる。
- Function hooksモジュール（`agent-toolkit/hooks/`の`*.ts`・`*.tsx`）: 変更パスを渡した`pyfltr run`で`function-hooks-types`を実行する。
  CIは生成型を用意しない。
  Claude Codeの`plugin-authoring`で生成した`claude-code.d.ts`を環境変数`FUNCTION_HOOKS_TYPES`へ絶対パスで渡し、一時設定と生成型はcommitしない。
  モジュールのテストは、同じPATH上の`claude`で`claude plugin test <worktree>/agent-toolkit`を実行する（引数はプラグインのルートで、`agent-toolkit/hooks`を渡すと`hooks/hooks.json`が見つからずエラーになる）。
- CIのコンテナージョブで`uv sync`が読む入力を変えたら`make ci-deps-check`を実行する。
  入力は`.python-version`、`ci.yaml`のmatrixのPythonのバージョンと「ネイティブ依存インストール」ステップ、リポジトリ直下の`uv.lock`と`pyproject.toml`の依存の宣言・`[tool.uv]`である。
  lockだけの更新と、`agent-toolkit/scripts/launch.py`の依存の変更に伴う直下のlockの更新も含む。
  CIと同じイメージ内でmatrixの各バージョンの依存導入と`uv sync`を再現し、手元では作れてもCIで失敗するsdistの問題などをpush前に検知する。
  Dockerが必要で、1バージョンあたり約1分かかる。
  再検証の記録は`docs/development/audit-records-project-verification.md`にある。
  該当節は「.claude/skills/develop-dotfiles/references/verification.md：変更範囲の検証の値：2026年10月18日」である。
- Windowsの実装・fixtureを変え、Linuxで同じ境界を観測できない場合は、`.claude/skills/develop-dotfiles/references/verification-publishing.md`「push前のチェックとCIだけが実行するチェック」の手順4へ進む。

## 検証コマンドの実行

`.claude/skills/develop-dotfiles/references/verification-execution.md`「検証コマンドの実行」へ進む。

## テストとCIの所要基準

`.claude/skills/develop-dotfiles/references/verification-execution.md`「テストとCIの所要基準」で判定する。

### pytest分割の所要記録更新

toolkitの3分割かブラウザーE2Eの2分割に偏りがあれば、両方を全件で実行した同じ成功run（developへのpushなど）から、`pytest-toolkit-junit-*`と`browser-e2e-junit-*`のJUnit XMLを全て取得する。
`gh run download`で成果物ごとのディレクトリへ展開した場合は、次の形で所要記録を作り直し、commitする。

```bash
python3 scripts/update_test_durations.py pytest-toolkit-junit-*/*.xml browser-e2e-junit-*/*.xml \
  --output agent-toolkit/agent_toolkit/_testing/test_durations.json
```

分割前のrunを使う場合は、ブラウザーE2Eの入力を`browser-e2e-junit.xml`の1本にする。
各runnerはCIの中で前のrunを取得せず、同じcommitの記録を使う。
公開後はtoolkitとブラウザーE2Eを別々に評価する。
最長の分割と平均の所要の比を更新前後で比べ、JUnitの試験集合が同じcommitの収集集合と一致し、分割間の重複がないことを確かめる。

## 返す報告に含める項目

実行したコマンド、run_idと終了コード、対象と利用側のテストを対応付け、`agent-basics:check-execution/references/diagnostics.md`「合否の判定」で確かめる。
結果には統合のCIと公開前チェックの判定、未実施・未確認の範囲と理由、基準を超えた所要時間とその判断を含める。
他の担当が後で読む時は、`agent-toolkit:report-to-user/references/report-formats.md`「検証結果と実行記録」に従い、読者が開ける要約か既存の保存出力（`.out`）の所在を添える。
`.out`に実行の引数や対象のコミットまたは実行時の作業ツリーの内容が無ければ、同じ実行について保存したそれらの所在も添える。
