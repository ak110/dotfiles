---
name: develop-dotfiles
user-invocable: false
description: >
  dotfilesの環境・専用worktree・一時複製・mise状態の準備、変更したatkの起動、依存更新、検証の選定・実行・判定、
  テストの配置・新設・編集・レビュー、テストとCIの所要、統合・公開・push前検証に使う。
  makeのupdate・test・format・setup-browser・setup-pwsh・test-browser、pyfltr・pytestの直接起動、画面の実描画も含む。
  commit type・メッセージ方針・.gitmessageの編集、Claude Code・Codex・Antigravity本体のバイナリ調査、review-sessionの固有資料の特定、
  dotfilesを含むprocess-wi（all-reposのオーケストレーターを含む）の所要目標と完了条件の適用時にも使う。
---

# dotfilesの開発手順

環境準備・検証・commitを担う担当は、本書の操作ごとの判断を先に使い、必要な実装の仕様・操作例・観測値を作業表と各節から選ぶ。
これにより、dotfiles固有の環境・検証・commitの決まりを外さずに、変更を壊さず統合・公開できる。
リリース運用は`release-dotfiles`、配布元と配布先の対応は`dotfiles-repo-layout`が扱う。

## 作業と資料

| 作業・条件 | 参照する資料（事実・操作例） |
| --- | --- |
| `make update`・`make update-actions`を実行の候補にする | `.claude/skills/develop-dotfiles/references/dependency-update.md`、更新後は本書「変更範囲の検証の値」 |
| `atk`のCLIの変更を、commit前に実プロセスで動かして確かめる | `.claude/skills/verify/SKILL.md` |
| commitのtypeを判定する | `docs/development/commit-types.md`（判定例） |
| `/atk-mode review-session`で本リポジトリ固有の振り返りの参照文書を読む | Claude Codeでは`~/.claude/docs/session-review-dotfiles.md`、Codexでは`~/.codex/docs/session-review-dotfiles.md`（原本は`.chezmoi-source/dot_claude/docs/session-review-dotfiles.md`） |

## 読込表

| 時点または条件 | 全文読む資料 |
| --- | --- |
| 不変条件のテストの検証対象を探索する時 | `agent-basics:check-execution/references/verification-scope.md` |

## 依存関係の更新

GitHub Actionsのハッシュピンだけなら `make update-actions` を使う。
それ以外は、`Makefile`の`update`と子targetが依頼対象を含むときだけ`make update`を候補にする。
両uvロックの更新後は`ci-deps-check`でコンテナー内の導入を確かめ、`prek autoupdate`、`mise lock`、`pinact`へ進む。
Rustのロックは `Cargo.toml` の制約内で更新し、fmt・clippy・testを実行する。
全体の検証の範囲は本書「変更範囲の検証の値」に従う。

## ホスト本体のバイナリの検索

公式資料と提供元のIssueで判断できない挙動は、実体のバイナリを`rg`の固定文字列検索（件数）とエスケープした正規表現（前後の文）で調べ、出力はmanaged-tempへ保存してから読む。
タイムアウトと該当なしを区別し、件数が少なければ文字列テーブルとJavaScriptソースの両方の一致を調べるため、`-m`で制限せず全件を保存する。
公式資料の欄の一覧に載っていないことは、ホストがその設定を読まない根拠にしない（Antigravityのスキルのfrontmatterの一覧は`name`と`description`だけだったが、本体は`disable-model-invocation`を読む）。
機能がないと判断する前に、本体の文字列を同じ方法で調べる。
Antigravityの観測と再検証は`docs/development/audit-records-antigravity.md`「.claude/skills/develop-dotfiles/SKILL.md：ホスト本体のバイナリの検索：2026年12月8日」にある。
検索例は`.claude/skills/develop-dotfiles/references/host-binaries.md`にあり、結果は`agent-basics:bugfix/SKILL.md`「場面ごとの確かめ方」に沿って公式資料・Issueと合わせて判断する。

## 所要時間と完了条件

本リポジトリのWIは、選定から、そのWIを含む公開のCI・反映の検収までを原則180分以内に収める（別cwdのall-reposのオーケストレーターも同じ。見直しは`agent-basics:quality-principles/references/qcd.md`の原則2）。
目標と実績を比べて超過した工程と原因を記録する。
繰り返す遅れや削れる負担の改善策は既存WIへ追記し、なければAWIにする。

レーン数の上限と費用の要件は`agent-toolkit:process-wi/SKILL.md`「レーン分けと配分」に従い、その枠内で配分・順序・共有検証と成功の再利用を比べる。
方式・性能の全量比較の計測は共有実行枠を占めるため必須検証と重ならない時間へ置き（本書「検証コマンドの実行」）、別セッションの計測はその担当と合意した空き時間で行う。
内部担当の同時数は、マシン全体の委譲先の上限（`atk config`の`agents_concurrency`。初期値は論理CPU数×1.5）を超えて見込まない。
計測範囲は`.chezmoi-source/dot_claude/docs/session-review-dotfiles.md`「セッションの所要時間目標」、比較の基準値は`docs/development/design-session-review-materials.md`「所要分析の基準値」に従う。

## コミットメッセージ方針

共通のメッセージ方針を変えるときは、エージェント向けの方針とGit入力時の案内の両方へ反映する。
原本と配布先の対応は `.claude/skills/develop-dotfiles/references/commit-message.md` にある。

## atk serveの画面と実ブラウザー

画面差分の計画と実行レビューの証拠には、`docs/development/concepts-user-entrypoints.md`の「ユーザー像」に照らした表を置く。
既存のまま残す要素も含め、要素ごとに判断か操作、常時表示・開閉・画面外の別を示し、対応を求める経路がUWIだけかを確かめる。

画面の配置は次に従い、実装前とUI/UXレビューで通常幅・狭幅を同種画面と比べる。
画面と通知（`atk serve`の画面とWeb Push、hookが出す画面）を作る・直す前と、その委譲・レビューの起動では、`docs/development/concepts-user-entrypoints.md`の「ユーザー像」「画面の表示」と本節の絶対パスを画面方針の原本として渡す。

- 端末ごとの比較・編集は1端末1行にし、切替ドロップダウンで代用しない（一覧のフィルター、狭幅での移動、作成先を1つ選ぶ入力は別）。
  同じアカウントの複数の端末の値は1つにまとめ、合算できないときは理由を添える。
- CLIと画面の表示値・表示条件をそろえ、件数・状態・案内は操作対象の近くに置き、取得失敗では影響する対象と取れる操作を示す。
- WIファイル名だけを太字にせず、詳細題名は本文以上のサイズにし、狭幅の折り返しで状態や閉じる操作を覆わず、同じ役割の部品は既存の配置・余白・文字階層を使う。
- ページや区画の操作ボタンと端末ごとの入力欄は右端、左は見出しと読む情報に使う（狭い幅の一覧へ戻るボタンのような移動の操作は除く）。
- 設定の行は意味の近い項目を隣に並べる（engine-orderは最後の`*_model`の行の直後）。
- 隠すと判断や操作が速くなる長い内容だけを折り畳み、常に使う操作や短い情報は題名や操作の行へまとめる。
- 表は列ごとの典型的な長さで幅を割り当て、短い値は長文の列の幅を奪わないよう別の列の補足へまとめ、同時に値を持たない列は1列にまとめる。

UI・ブラウザー経由のサーバー処理・静的資産・実ブラウザー試験を変えたら、`make test-browser`と同条件で影響操作を確かめ、代表操作をテストの入力とassertionへ対応付け、表示と最終の保存結果を区別して検収する。
試験の対応と起動例は`.claude/skills/develop-dotfiles/references/browser.md`にある。
レーンは本書「レーンのブラウザー受入」を使い、全量と統合の判定はCIの`browser-e2e`に任せる。

- Linuxの実ブラウザー試験はCIと同じ固定のフォント（`agent_toolkit/_testing/browser_fonts.py`）だけで描き、取得できないときに試験が示す取得のコマンドを実行してから再実行する。
- `make setup-browser`と`make setup-pwsh`は端末所有者が実行する初期セットアップであり、エージェントは端末のシステム設定を認可なく変えない。
  前提がなければ認可済みの使い捨て環境か、pushしたbranchのCI（`browser-e2e`）で確かめ、どちらもできないときだけ不足と未実施の検証を報告して導入を依頼する。
- 手動描画は空の一時領域と空きポートで起動し、importの前にホームと状態を隔離する。
  WI・計画・セッション記録・キャッシュの実体が一時領域にあることを確かめ、領域外のパスや実リモートを拒否し（CLIの現行・旧形式の設定も同じ）、Web Pushとホストを操作する週次処理を起動しない。
  時刻表示を変えたら前日・日付またぎ・冷却を含むデータで確かめる。
  描画はブラウザーツールか既存のPlaywrightで観測し、止め方は`.claude/skills/develop-dotfiles/references/browser.md`「手動検証の公開操作」に従う。
- 失敗時はpytest末尾かCI job要約の「ブラウザー試験の失敗」から証拠の所在を読み、`failure.txt`と`*-trace.zip`で操作を調べる。

## 文書の語調の診断

`agent-doc-tone` の報告では `.claude/skills/develop-dotfiles/references/verification-values-tone.md` の終了状態と閾値を参照し、指す対象が文脈から明確でない指示語を対象が分かる語へ変え、不要な否定を肯定形へ直す。
明確な禁止、専門用語、正式名称、引用、検出データと保存形式名は用途を区別して保つ。

## 作業ツリーの準備

1. 恒久環境と回収する検証用の環境を分ける。
   試行用worktreeは`atk trial-worktree create`で作って`id`を回収まで控え、裸の`git worktree add`やコピーで代用しない。
   回収予定の領域はローカル依存の同期だけにとどめ、CLI導入、bootstrap、Git hook・テンプレート変更は恒久環境に限る（該当する操作は`.claude/skills/develop-dotfiles/references/worktree.md`）。
   一時複製でWindowsの更新を最後まで試す場合は、本書「Windowsの更新を最後まで試す」を使う。
2. 複製元と異なる`mise.toml`や専用状態領域を使う場合は、作成者が検証前に設定の絶対パスを`mise trust`へ渡す（linked worktreeは元checkoutのルートの設定、複製なら複製先）。
   専用状態領域の利用・信頼登録が許可されなければmiseが要る検証を未実施とし、許可されるときは検証にも同じ環境変数を渡す。
   既存登録を上書きする`MISE_TRUSTED_CONFIG_PATHS`は使わない。
3. 信頼登録後にルートの`make sync`で専用のルート`.venv`を`uv.lock`と`.python-version`に合わせ、`agent-toolkit/`には別の仮想環境を作らない。
   PyPIの名前解決に失敗し、許可されたローカルキャッシュ（`pyproject.toml`の`[tool.uv] sources`のGitHubのタグの依存を含む）が使えるときだけ`UV_OFFLINE=1 make sync`を試し、後続のuvにも同じ値を渡す。
   同期できなければ依存する検証を未実施とする。
   Makeの外からuvを起動するときも、この専用環境を使うことを確かめる。
   公開CIの失敗を試行用worktreeで再現するときは、試行のルートで同期前に `export UV_PROJECT_ENVIRONMENT="$PWD/.venv"` とし、`make sync` が成功したら同じシェルで検査する。
   この一連の操作はサブシェルに閉じ、子コマンドでも同期先を変えない（例は`.claude/skills/develop-dotfiles/references/worktree.md`）。
4. 変更した`atk`を動かす担当とその委譲先・入れ子の操作へ、対象worktreeの`agent-toolkit/scripts/atk`の絶対パスを渡し、`info`のrootで照合する。
   `agents_server`を直接動かすときは親子とも通常の世代登録簿と分ける（解決順と環境変数は`.claude/skills/develop-dotfiles/references/worktree.md`）。
5. プロセス終了後にrun-commandsの`finish`で回収し、変更・合成コミットを捨てるときだけ`--discard`を使う。

## テスト配置

テストの要否は`agent-basics:testing-standards/SKILL.md`、期待値の出所と検証単位は同書「検証単位の選定」に従う。

- テストは対象の近くに置く。
  Pythonモジュールの単体テストは同じディレクトリの`<name>_test.py`、実物を読むテストは対象と同じか最も近い上位のディレクトリに置き、離れた配置の理由はcommit本文に残す。
- 複数の領域にまたがる不変条件のテスト（横断テスト）は`*_invariant_test.py`として動作テストと分ける。
- 共通ヘルパーは`pytools/_internal/_test_helpers.py`、直下の`_test_helpers.py`、`scripts/_scripts_test_helpers.py`に置き、モジュール名を重ねない。
  `agent-toolkit/`のテストは`pytools/_internal/`を参照せず、共通処理はagent-toolkit-edit「agent_toolkitパッケージの配置と層」のテスト専用パッケージに置く。
- 隔離は`agent-toolkit/agent_toolkit/_testing/isolation.py`の共通の仕組みだけを使う。
  ホーム・設定・保存先はテストごとの一時ディレクトリを指すため、保存先の解決関数（`state_dir`など）の差し替えや`HOME`・XDG・`AGENT_TOOLKIT_PRIVATE_NOTES`の再設定は行わない（試験が用意した場所を入力として渡すときを除く）。
  裏の処理（private-notesの同期、掃引、利用枠の取り直し）は既定で止まっており、観測する試験だけが同モジュールの`allow_owned_background_sync`・`allow_automatic_sweep`・`allow_usage_refresh`で許可する。
- 実際のGit操作を伴うテストは、状態をテスト自身の一時リポジトリに作ってすべてのGitコマンドで対象を明示し（`_testing/git_repository.py`）、cwdは実行元リポジトリのルートのまま保つ。
  再検証は`docs/development/audit-records-project-verification.md`「develop-dotfiles：Git動作テストの状態準備：2026年10月9日」にある。
- 実OSのプロセス走査、実インストーラー、SSH、ループバック以外への接続は、`real_host`のmarkerがない試験では拒否される（試験が起動した子プロセス内の操作は止めない）。
  起動したプロセスの走査は同モジュールの`own_process_tree`で自分の子孫に限り、ホスト全体の走査や実インストーラーの起動が契約の試験だけにmarkerを付ける。
- pytestの外の単発スクリプトで公開コマンドを呼ぶ検証（hook入力の再生など）は、保存先を個別に差し替えず、同モジュールの`isolated_development_state(root)`の区間内で呼ぶ。
- 子プロセスは既定で隔離を継承するため、`env`を渡さずに起動する。
  ホストの状態自体を検証するテストだけが`host_environ()`で`env`を作り、渡せない形態では`restore_host_environment(monkeypatch)`で対象の設定と状態を別の一時ディレクトリへ退避し、`ci.yaml`の対象ジョブと同じランチャー経由でも実行する。
  miseのランタイムの解決は`uv run --frozen python scripts/run_mise_runtime_tests.py <runtime名> -- <pytest引数>`で確かめる。
- パッケージを取得して実行する外部ツール（pnpmの`dlx`、corepackなど）のテストは、同モジュールの`share_package_caches`で取得物のキャッシュの保存先だけをホストと共有する。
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
  レーンとimplementでは本書「実行の記録と検証範囲」の手順6の`--review-static`が全件実行するため選び直さない。
  同じパッケージ内の複数のモジュールから呼び出し元などを列挙する試験は名前で選ばれないため、列挙範囲が変われば含める。
- コミットフックはステージ済みファイルの整形・軽量なlint・構文チェック・秘密鍵検出に加え、変更ファイルのtextlint・文書量の上限（file-lines）と、変更に当たる形式検証の記録を照合する。
  pytestとリポジトリ全体の検査は変更範囲の`pyfltr run`とCIが担う。
  Rustの`cargo fmt --check`と`cargo clippy`は対象クレートで手動実行するか、CIの`rust-lint`で確かめる。
- 重要経路の一覧（`scripts/golden_paths.json`）の`tests`はルートからの相対のnode IDのため、ルートをcwdにして実行する。
- 手順を通す試験は`agent-toolkit/agent_toolkit/_atk/process_flow_*e2e_test.py`と`agent-toolkit/agent_toolkit/_agents_server/delegation_flow_e2e_test.py`である。
  `agent-toolkit/skills/`の`process-wi`・`process-loop`・`exec-review`・`delegate`を変えたら含める。
  それが呼ぶ実装（`agent-toolkit/agent_toolkit/_atk/`の`lane*.py`と`wi/`、`agent-toolkit/agent_toolkit/_agents_server/`、`agent-toolkit/skills/atk-mode/scripts/`の`check_selection*.py`・`selection_*.py`）も同じ。
- 役割の新設では`scripts/sync_generated_files_test.py`、`start`の公開入力の受理条件の変更では`agent-toolkit/agent_toolkit/_agents_server`全体を含める。
  会話・委譲の環境変数入力の追加では`agent-toolkit/session_environment_invariant_test.py`を含める。
- WI画面のアセットと擬似DOM: `_atk/serve/static/`の`common.js`、`wi.js`、`wi_*.js`、`index.html`と`_testing/serve_support.py`を変えたら、
  `uv run --frozen pytest -p no:cacheprovider agent-toolkit/agent_toolkit/_atk/serve`を実行する。
  画面試験（`-m browser`）はこの実行に入らず、統合時検証も静的資産の変更からは選ばないため（選定は本書「統合の最終検証」の参照先）、`_atk/serve/static/`か`browser_*_test.py`を変えたレーンは、統合準備の報告の前に本書「レーンのブラウザー受入」を行う。
- 期待値を持つテスト: `agent-toolkit/agent_toolkit/_hooks/`のエンドユーザー向け通知を変えたら各hookの`<hook名>_test.py`を実行し、通知や復旧案内の撤去では生成関数名と旧文言の両方で別ファイルのmockと期待値も探す。
  serveのAPIの辞書へ項目を足す変更では辞書全体を完全一致で比べるテスト（`agent-toolkit/agent_toolkit/_atk/serve/assets_test.py`、`assets_detail_test.py`、`cli_detail_test.py`など）を含める。
  hooks設定を新たに読む処理ではその処理を実行するテストのfixture、目的文や説明文の変更では旧文言を期待値に持つテスト（`agent-toolkit/agent_toolkit/_atk/agy_launch_test.py`など）を含める。
  参照コメントの撤去では、それだけが監査見出しを契約へ結び付けていないかを調べ、唯一なら接続を保ち、監査の限定テストで確かめる。
- 別の構文で定義を読むテストは`pyfltr fast`の対象外のため個別に指定する。
  `.github/workflows/`のジョブ名・ステップ名やpytestの対象指定の変更では`ci_workflow_test.py`、`ci_workflow_ownership_test.py`、`ci_workflow_windows_test.py`、`agent-toolkit/hooks/hooks.json`・`hooks.codex.json`の登録内容や`agent-toolkit/agent_toolkit/hook.py`と各イベント処理が読むモジュールの変更では`agent-toolkit/agent_toolkit/hook_test.py`を含める。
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
  使用したすべての型が同じバージョンだと確かめられない成功は暫定であり、本書「push前のチェックとCIだけが実行するチェック」の手順2のとおり確かめ直す。
  モジュールのテストは`claude plugin test <worktree>/agent-toolkit`（引数はプラグインのルート）で実行する。
- CIのコンテナージョブで`uv sync`が読む入力を変えたら、`make ci-deps-check`を実行する。
  入力は`.python-version`、`ci.yaml`のmatrixのPythonのバージョンと「ネイティブ依存インストール」ステップ、直下の`uv.lock`と`pyproject.toml`の依存の宣言・`[tool.uv]`で、lockだけの更新を含む。
  Dockerが必要で、1バージョンあたり約1分かかる。
- Windowsの実装・fixtureを変え、Linuxで同じ境界を観測できない場合は、本書「push前のチェックとCIだけが実行するチェック」の手順4へ進む。

### pytest分割の所要記録更新

toolkitの3分割かブラウザーE2Eの2分割に偏りがあれば、両方を全件で実行した同じ成功run（developへのpushなど）の`pytest-toolkit-junit-*`と`browser-e2e-junit-*`のJUnit XMLをすべて`gh run download`で取得する。
`.claude/skills/develop-dotfiles/references/verification.md`の操作例で所要記録を作り直してcommitする（分割前のrunではブラウザーE2Eの入力を`browser-e2e-junit.xml`の1本にする）。
最長の分割と平均の比を更新前後で比べ、試験集合が同じcommitの収集集合と一致し分割間で重ならないことを確かめる。

## 検証コマンドの実行

段階の選び方と超過時の検討は`agent-basics:testing-standards/references/testing.md`「速度」に従い、所要時間の比べ方は`agent-basics:check-execution/SKILL.md`「読む出力」に従う。
共有枠の対象と具体コマンドは `.claude/skills/develop-dotfiles/references/verification-execution.md` の対応表を使う。

読み取り専用のサンドボックスでは、pytestと枠を使う検証は一時領域と`execution.queue.lock`へ書けず、試験の前に終わる（`No usable temporary directory`、`Read-only file system`）。
この診断を受けたら起動のオプションを変えて再試行しない。
対象のcommitと一致する既存の成功記録を`pyfltr list-runs`で探し、なければ同じコマンドをホストの承認手段でサンドボックスの外で実行し、承認されなければ理由を添えて未実行とする。

### 短い検証を共有枠の外で進める

短い検証は次の2つの経路で共有枠の外を使い、統合時検証などの長い検証が枠を2つとも持つ間も待たない。
条件を満たさない実行は自動で通常の枠を使う。

- 少数の試験を指定したpytest: 試験ファイルかnode IDだけを5件以下指定し、所要の記録（`agent-toolkit/agent_toolkit/_testing/test_durations.json`）の合計が30秒以下で、既定のマーカー選択のまま分割しない実行が対象である。
  xdistを使わず少数の試験専用の枠（ホスト全体で1つ）で動く。
- 少数ファイルの静的検査: `pyfltr run --no-fix --no-always-targets --commands=<ツール> --short-static=<ツール> <ファイル>`で、作業ディレクトリ内の通常ファイル8件以下を対象にする。
  `--commands`のすべてを`--short-static`へも並べる。
  dotfilesで指定するツールは`ruff-check`と`file-lines`とする（`textlint`は枠外で実行できない）。
  `file-lines`は全体を読む`pyproject.toml`、`.gitattributes`、`scripts/check_file_lines.py`、`scripts/skill_budgets.json`には使わない。
  成功記録を他の工程へ渡すときは、作業ツリーの環境のpyfltr（`.venv/bin/pyfltr`など）と同じ引数を`verify-command`に渡す（`uv run`で包むとpyfltrの実行と判定しない）。

統合の検証（`scripts/pyfltr_precommit.py --integration`）は通常の枠を使う。
操作例1は`.claude/skills/develop-dotfiles/references/verification-execution.md`にある。

### 実行の記録と検証範囲

シェルからの起動は`agent-toolkit:verify-changes/SKILL.md`「統合実行ツール経由の起動」に従う。
Codexで共有枠を取るpyfltr検証は、操作例2（`.claude/skills/develop-dotfiles/references/verification-execution.md`）の形で実行専用のprefixに出力と終了コードを残す。
起動応答を失っても再起動せず、`.exit`がなければ終了未確定、0以外は成功としない。

方式や性能の比較の全量計測は受入の検証と分け、記録の再利用と代表対象での比較を先に選び、全量でしか判断できない比較だけを自分の必須検証と重ならない時間帯に直列に置く（受入の検証は直列化しない）。

1. 対象を本書「変更範囲の検証の値」で確定する。
   `.venv`を作り直しうるチェック（`uv run --python`や依存の更新など）は、同じ仮想環境のパスでは直列に、並行するなら別のパスで実行する。
2. レーンや統合前の自動修正は、変更したファイルと、そのファイルに必要な整形ツールを明示して実行する。
   例: Pythonファイルの整形は`uv run --frozen pyfltr run --no-always-targets --commands=ruff-format <変更したPythonファイル...>`を使う。
   ファイル名が得られなければ実行しない。
   整形設定を変更した場合など、全体への適用が必要なときだけ`make format`を使う。
   対象と設定だけを調べるなら`--plan`を使う。
   調査・計測では対象ファイルを変更しない検査を選び、`--no-fix`で自動修正を抑える。
   `--no-fix`だけでは`ruff-format`などのformatterの書き換えは止まらない。
   commitの前に整形と生成物の更新を済ませて内容を確定する。
   分岐の効果を確かめる差分は`git diff --no-ext-diff --src-prefix=a/ --dst-prefix=b/`で保存し、`git apply`・`git apply -R`で適用・復元する（`diff.noprefix=true`でも解決できる形）。
3. 変更したPythonファイルのコメントは、重い検証やcommitの前に`uv run --frozen python -m pyfltr.comment_check <変更したPythonファイル...>`で確かめる。
   ソースの初回編集では代表ファイル1件で検査が対象へ到達したかと診断の有無を別々に確かめ、違反を直してから同じ書き方を他のファイルへ展開する（対象の限定に失敗しても全体へ広げず、未実行と診断なしを区別する）。
4. commitする内容を確定してから、変更範囲の型・lintとpytestを実行し、失敗を直したら同じ形で実行し直す。
   `develop`・`master`・`main`以外のブランチ（レーンと内部群の作業ブランチ）では`--no-always-targets`を付け、変更ファイルと、変更が壊しうると分かっている試験を実行する。
   候補のCI全体を待つかは本書「統合の最終検証」の手順2で判定し、条件外でも`--required-only`なしで実行してよい。
   miseツールを使う検証は`uv run --frozen python scripts/prepare_verification_tools.py --tool <miseの設定名> <実行名> -- <検証コマンド>`で不足だけを導入してから起動する。
5. 失敗の確かめ直しには次の形を使う。
   - 失敗した試験だけは`--only-failed --from-run <初回のrun_id>`で実行する。
     `--from-run`を省くとホスト全体の直近の実行を参照し、自分の失敗が残っていても終了0になる。
   - 単一の試験や切り分けは直接pytestで確かめ、収集件数を見る。
     `-o`・`-p`はpytest固有で、`pyfltr run`へ渡すと終了2になる。
     `-o addopts=''`では`-p no:cacheprovider`も付け、並列化だけを止めるのは`-n 0`とする（`-p no:xdist`は収集前に終了4）。
   - リポジトリの外（managed-tempなど）に置いた一時の試験は設定と隔離が読まれない。
     ルートをcwdにして`uv run --frozen pytest -n 0 -c pyproject.toml --rootdir . -p conftest <一時の試験の絶対パス>`で起動する（ブラウザー試験は`-m browser`を加える）。
   - 回収予定のレーンで出力を残す場合は、対象ディレクトリがない状態で`uv run --frozen python scripts/capture_lane_generated.py <hypothesis|statusline|claude-types>`を使う。
6. commitする（操作例3で先に静的検証した記録の絶対パスを`DOTFILES_PRECOMMIT_STATIC_RECORD`へ渡すと、indexと実効設定が一致する限りその検査を省く）。
   commit後、初回の実行レビューへ結果を渡す前に、追跡ファイルに未commitの差分がない状態で操作例4の`--review-static`を実行し、成功記録を渡す（レーンとimplementのどちらも通る）。
   関所は変更ファイルのlint（textlint、文書量の上限、`verification-sync`を含む）、リポジトリ全体の型検査（ty）、常時対象の横断テストを順に実行し、代用できるのは同じHEADの`--review-static`の成功記録だけである。
   その前に`scripts/removed_names_check.py`が、`.py`で撤去・改名したPythonの定義名への残った参照（`mock.patch`の対象パスなどの文字列を含む）を探す。
   元の定義を指すと静的に解決できた参照（定数で書いた属性・import・対象パス）があれば、試験が実行しない関数本体の中でも止まるので、統合準備の前に直す。
   同名の一致は調査候補として表示するだけで続行するため、別の定義を指すかを読んで確かめる（Python以外の定義は対象外）。
   実行時に名前を組み立てる参照（文字列の連結で作る属性名や対象パスなど）は解決できず候補にも出ないことがあるため、そうした箇所は自分で確かめる。
   post-applyの工程表の試験（`pytools/post_apply_steps_test.py`）は関所の対象に含まれないため、post-applyの工程を変えたら変更範囲の検証で選ぶ。
   レビュー指摘の修正をcommitしたら、統合準備の報告の前に統合入力のHEADで同じ関所を再実行する。
7. 統合の最終検証は本書「統合の最終検証」に従う。

### レーンのブラウザー受入

レーンの実ブラウザー受入は、変更した操作・共通部品の利用側に関わるファイルかpytestのnode IDを指定する。
ブラウザーを準備済みのworktreeで、全量の`make test-browser`と同じ開発モード、マーカー、検証プラグインを使う。

操作例5（`.claude/skills/develop-dotfiles/references/verification-execution.md`）の初回は同じ引数に`--collect-only`を加え、必要な受入シナリオが対象に入ったことを確認する。
レーンは選んだ試験を実ブラウザーで実行し、統合で再利用するなら同じargv・cwdの`verify-command`で実行した`record_path`を渡す。

## テストとCIの所要基準

テストの種類別の改善判断値は`.claude/skills/develop-dotfiles/references/verification-execution.md`にあり、通常の試験はローカルの実時間で1秒未満を目安にする。

- pytestは試験が所有するCPU（テストのthreadと、そのテストが起動したThread・ThreadPoolExecutorの処理。子プロセスと待機は除く）と実時間を別に判定する。
  初回importと旧世代の自動GCを控除したnet CPUが0.5秒以上なら警告だけで、マージまで進めてよい（改善が要る試験はAWIにする）。
  個別の警告ラインは`pytest.mark.cpu_limit(seconds, reason=...)`（試験本体だけなら`call_limit`）で指定する。
  控除前のgross CPUが`max(10秒, secondsの10倍)`以上なら失敗する（`seconds`の既定は0.5秒で、`call_limit`は使わない）。
- ハングはpytest-timeoutで10秒を既定に打ち切り、CIは環境変数`PYTEST_TIMEOUT`で90秒にする。
  統合時検証（`scripts/pyfltr_precommit.py --integration`）、`-m browser`、エージェントの会話の中の起動（委譲先を含む）では、`PYTEST_TIMEOUT`と`--timeout`がなければ共通プラグインが`LANE_PYTEST_TIMEOUT`（60秒）を使う。
  このため担当は値を指定しない。
  正常時にも既定を超える試験は先に短縮を検討し、実境界の検証に時間が要るなら手元の所要から`pytest.mark.timeout`で個別に指定する。
  共通プラグインは短い個別の値を`PYTEST_TIMEOUT`か`--timeout`の値まで引き上げるため、CIの遅さに合わせて個別の値を足したり上げたりしない。

CI workflowの全体の改善判断値は、実行開始から必須ジョブの終了までの実時間10分（キュー待ちと承認待ちは除く。以前の同じworkflowの成功実績8〜9分に余裕を持たせた値）とし、公開とPRの検収の担当は律速ジョブの準備・本体・終了処理の内訳を記録して、超えたら原因を調べる。

`ci.yaml`・`audit.yaml`・`release-statusline.yaml`の各ジョブの`timeout-minutes`は遅延を失敗として検出する上限である。
値は同じジョブ（OS・行列・所有の有無）の直近60 runの正常完了（実処理のstepを実行した成功）の最大所要時間に、その50%と60秒の大きい方を加えて分単位に切り上げる。
集約するジョブは自身の開始から終了までを数え、正常完了が少ないジョブは前の同じ定義の実績で補って範囲を変更記録に残し、構成や律速の処理を変えたら変更後の実績から算出し直す。
pytestの分割間で所要に偏りがあれば本書「pytest分割の所要記録更新」で記録を更新する。

## 統合準備での行数検査

マージするレーンの担当は、候補を確定して準備完了を返す前に、候補の作業ツリーで比較先の完全OIDを指定した行数検査の成功記録を用意する（`.claude/skills/develop-dotfiles/references/verification-publishing.md` の操作例）。
候補HEAD・比較先・引数が一致する成功記録があればその`record_path`を受理する担当へ渡し、入力が変わったときだけ実行し直す。
受理する担当は原本の`git_head`が統合入力HEAD、`git_status`が空配列、`wrapper_exit_code`と`child_exit_code`が0で、`argv_digest`が現在の統合先の完全OIDを入れた引数列と一致することを確かめる。
上限・例外は統合時と同じとし、合成後の検査を準備の検査で代えない。

## 統合の最終検証

統合時とpush前に手元で回す検証は、`agent-toolkit:publish-changes/SKILL.md`「検証とCI」手順3の比較で選ぶ。
本節と次の2節は、dotfilesでその比較に使う事実と、事実が変わらない間の既定の選択を示す。

- 統合時の検証（`scripts/pyfltr_precommit.py --integration`。lintと試験の対象は次の行の参照先）は、担当が統合準備の報告の前に承認を求めるHEADで実行する。
  `atk lane integrate`は`--run-verification`を付けた統合でだけ、統合のときにも再実行する。
  どちらも同じHEADの成功を再利用しない。
  pytestは変わった試験と常時対象だけを実行し（暫定）、失敗後に直した候補の再実行は、前回の記録を受けて前回の失敗とその後に変わった試験へ限定する。
  試験の選定条件と例外、全体へ戻る条件、所要の観測は`.claude/skills/develop-dotfiles/references/verification-publishing.md`「統合時の検証の実装と観測」だけに置く。
- 統合の後に`develop`へpushしたcommitのCIが全体を検証し、developを追跡するホストはCI成功の後に`update-dotfiles`で反映する。
  `develop`のCIの失敗はホストを壊さず、修正をレーンで次のpushへ入れる。

1. 統合する担当は、統合先の最新内容へ追随した候補をcommitし、process-wiの統合条件を満たして`atk lane integrate`を実行する。
   レーン固有の検証は、統合時の検証が覆わない検証（受入の操作、統合時の検証がpytestで実行しない、変更モジュールを使う試験など）とし、なければ変更ファイルに当てる最も軽い検査（文書だけの変更なら文書のlint）とする。
   担当は統合の種類によらず、レーン固有の検証を統合準備の報告の前に実行し、成功を`integration_ready`の`verification`へ含める（`agent-toolkit:delegate/roles/exec.subagent.md`「レーンの相の報告」）。
   統合の種類で変わるのは、その後のCLIの実行だけである。
   既定の統合ではmanifestの`verification`に入れず、CLIは実行しない。
   `--run-verification`を付ける統合では、同じargvをmanifestの`verification`へ入れ、CLIが統合のときに再実行する（`agent-toolkit:process-wi/SKILL.md`の同じ規定）。
   このときだけ、同じ候補HEADで済んだ成功をmanifestの`verification_records`へ渡すと、CLIは再実行せずに再利用する。
   次の4行は、どちらの場合もレーン固有の検証のargvに当てる。
   画面試験（`browser`マーカーの試験）は`pyproject.toml`の`addopts`が既定で除くため、ファイル名を並べただけでは0件の選択で終了5になる。
   操作例5（`.claude/skills/develop-dotfiles/references/verification-execution.md`）の引数で渡し、manifestの配列では引用符を除いて`-o`、`addopts=`と書く。
   同じargvに`--collect-only`を付けて1件以上選ばれることを先に確かめ、成功記録は同じargvの`verify-command`で作る（収集は成功記録にしない）。
   マーカーなしの補助試験は通常のpytestとして別に渡す。
   CLIはmanifestの`verification`の空の配列も受け付けるが、`--run-verification`で統合先のmergeが要るときは空だと止まる。
   統合許可を求める前に、承認を求めるHEADを`--reviewed-head`に渡した`atk lane integrate --check-only`を常に実行する。
   出力の`target_contained`が偽のときは`project_verification`が空で返るため、検証不要とは扱わず、統合先を候補へmergeしてから再検査する。
   `target_contained`が真で`project_verification`が空のときだけ、実行する統合時の検証はない。
   空でなければ、そのargvを承認を求めるHEADの作業ツリーで実行し、成功を`integration_ready`の報告へ含める（`agent-toolkit:delegate/roles/exec.subagent.md`「レーンの相の報告」）。
   統合許可の後に候補が変わる（統合先が進んで統合のときにmergeが入る）と、CLIは新HEADの検証を求めて止まる。
   `--run-verification`を付けると、CLIが統合のときに統合先と合成した候補でmanifestの`verification`と`project_verification`を再実行する。
   付けなければ、旧候補の値を再利用せず、新HEADを`--reviewed-head`に渡した`--check-only`を取り直す（`project_verification`のargvは統合先のOIDを含み、旧候補の値は古い）。
   出力の`project_verification`とレーン固有の検証を新HEADの作業ツリーで実行し、同じ新HEADを`--reviewed-head`に渡して`--restart-review`で再実行する（止まったときのCLIの`next_action`も同じ手順を示す）。
   `--run-verification`の所要（同資料の観測。pytestは変わった試験と常時対象だけ）とCPUを2回払う費用を、合成した候補で初めて失敗しうる検査（`verification-sync`など。`--review-static`は合成前の候補で照合する）の失敗を許可後に直す再レビュー・再許可と比べる。
   生成物、設定、合成で初めて失敗しうる検査の対象を変えた候補では付け、変更範囲の検証が対象を覆った候補では付けず、選んだ理由を引き継ぎ記録へ残す。
   レーンの差分（`git diff --name-only <統合先の完全OID>...HEAD`）が`.claude/skills/*/SKILL.md`のfrontmatterの`verifies`に当たるときは、比較に依らず`integration_ready`の前に次を済ませる。
   そのスキルの網羅検査を再実行し、`uv run --frozen pyfltr verification-sync --update <スキルのパス>`で`verified-digest`を更新してcommitする。
   その後`uv run --frozen python scripts/pyfltr_precommit.py --review-static <統合先の完全OID>`で照合を通す。
2. 統合準備完了の前に、レーンの作業ツリーで`uv run --frozen python scripts/ci_candidate.py --required-only <統合先の完全OID>`を実行する。
   統合先からの変更が、200件以上、`.github/`か`scripts/ci_*.py`、性能検査の基盤、Windowsだけで動く経路のいずれかに当たれば候補のCI全体（約11分）を待ち、失敗したら同じレーンで直してから報告し、当たった条件を統合準備の記録へ残す。
   当たらなければpushせずに終了0で返り、待つ間に統合先を候補へmergeし直したら新しいHEADで再実行する。
   根拠は`docs/development/design-release-verification.md`にある。

### 合成直後の短い検査

複数レーンを合成した直後（`agent-toolkit:delegate/roles/lane-integration.subagent.md`「複数レーンの集約」手順2）と、競合を解いた後の統合時の検証の前に、次を実行する。
失敗したら統合時の検証を始めずに直す。

```sh
uv run --frozen python scripts/check_file_lines.py --integration-base <統合先の完全OID>
uv run --frozen python -E scripts/sync_generated_files.py && git diff --exit-code
uv run --frozen python scripts/removed_paths_check.py <統合先の完全OID>
uv run --frozen python scripts/removed_names_check.py <統合先の完全OID>
uv run --frozen pytest -q -n 4 skill_reference_form_invariant_test.py agent_toolkit_reference_invariant_test.py agent_toolkit_reference_headings_invariant_test.py agent-toolkit/agent_toolkit/_hooks
```

合成後はcommitのhookを通らないため、生成物の同期は生成し直して差分が出ないことで確かめる。
一方のレーンが消した・改名したファイルや定義を他方のレーンの変更が参照する不整合は各レーンの検証では確認できないため、残った参照を2つの検査で探す（所要は合わせて数秒）。
見出し参照の試験は移った節への参照の失効を、`_hooks`の試験は通知と期待値の参照文字列のずれを検出する（高負荷時で約2分）。

## 公開前の検証

リリース方式は`develop`へのpushと全体CI、`release-dotfiles`によるCI成功済みPRの`master`へのマージとする。
既存の公開用checkoutは反映後の最初のpushより前に`make install-plugin-version-hook`でバージョン検査を導入する。
`develop`へは統合後すぐにpushしてCI全体を並行させ、push前に手元で広域の検証を重ねず、レーンと統合で同じtreeに済んだ検証を公開の担当が繰り返さない。
リリースの候補は`.claude/skills/release-dotfiles/SKILL.md`「手順」のとおりpush CIが成功した`develop`のcommitから選ぶため、`develop`のCIの失敗はリリースを止めない。

1. `rust/claude-statusline/`に変更があれば、`.claude/skills/release-dotfiles/SKILL.md`「前提: statuslineのバージョン」に従う。
2. 本書「push前のチェックとCIだけが実行するチェック」の手順を実行する。

## push前のチェックとCIだけが実行するチェック

push前の検証は`agent-toolkit:publish-changes/SKILL.md`「検証とCI」に従う。
次の手順2・3のチェックはCIのpyfltrが無効にしており、欠陥がCIを通ってホストへ届くため、既定ではpush前に手元で回す（実処理は約2秒と約13秒）。
同じtreeで成功済みのチェックは省き、成功記録の所在を返す。

1. `make sync`で仮想環境を`uv.lock`と`.python-version`へ合わせる。
2. `develop`の通常公開で型検査を実行する場合は、公開担当が先に`claude --version`と、`scripts/check_function_hooks_types.py`が選ぶ全ての型の先頭行（`// Written by Claude Code <版>.`）を照合する。
   探索順は`FUNCTION_HOOKS_TYPES`、作業ツリーの生成型、同版の同梱型である。
   読める同版の型があれば再利用し、古い生成型などが優先される場合は今回の検査だけ`FUNCTION_HOOKS_TYPES`に同版の型の絶対パスを指定する。
   なければ同じホストで同版を実行中のClaude Code担当に、組み込みSkillの`plugin-authoring`を一度起動してもらう。
   既存の担当を使えないときだけ、認可と利用枠の範囲内で同版の担当を新たに手配する。
   公開担当が検査直前に版と読み取りを再確認し、準備できなくても検査は省かない。

   `uv run --frozen pyfltr run --commands=function-hooks-types`を単独で先に実行する。
   型が未展開で止まったら（検査コマンドの終了コード2。pyfltrの`command`レコードの`rc`で、pyfltr全体の終了コードは1）、出力が示す操作を取って同じコマンドを再実行する。
   push前の成功記録にするのは、出力に「型のバージョン確認: 使用した全ての型がPATH上のClaude Codeと一致 <版>」の行がある終了0だけとする。
   pyfltrのJSONLの既定出力は成功時に検査の出力を出さない。
   そのため、pyfltrの終了0と、検査コマンドの生出力にその行があることの両方を確かめる。
   生出力は`header`レコードの`run_id`を渡した`uv run --frozen pyfltr show-run <run_id> --commands=function-hooks-types --output`で読む。
   その行がない終了0（別のバージョンか版の分からない型が混じる）は暫定であり、同じバージョンの型で再実行する（できなければ暫定の結果と理由を返す）。
   同じtreeの成功を再利用するときは、その行の版が今の`claude --version`と同じことを確かめ、異なれば再実行する。
3. `uv run --frozen pyfltr run --commands=claude-plugin-validate`を実行し、結果を確かめてから公開へ進む。
   CIがこの検査を無効にするのは、`claude` CLIをCIへ安定して導入できないためである（commit `e65d480537`）。
   CIとローカルの担当の一覧は`.claude/skills/develop-dotfiles/references/verification-publishing.md`にある。
   `statusline-version`はCIのジョブが、`plugin-version`はリリースPRのCIと`scripts/release_dotfiles.py prepare`が確かめるため、手元では実行しない。
4. Windowsの分岐の実装、公開ランチャー、テストの入力・配置・共有fixtureを変え、同じ結果を手元で観測できない場合は、公開branchへ反映する前に認可済みの候補branchの既存CIでWindows側を確かめる。
   Linuxで模した判定値と実Windowsの保証の分け方は`agent-basics:testing-standards/SKILL.md`「プラットフォーム分岐の検証」に従い、Linuxで完全に観測できる変更はローカルの検証と通常のCIで終える。

Windows実機のテストにはテスト側へ`windows` markerを付ける。
CIの領域選択を変えるときは、選ばずに成功とした結果と判定の失敗・出力の欠落を分け、必須check名と失敗の伝播を保つ（Pythonのpytest・lint、完全導入と更新の検証には領域の選択を当てない）。

## CI試験の初回結果を確認する

CIの対策の効果は、対策を含む最初のOIDと反映日時を起点に記録し、その後のpush（`develop`の新しい20件）とPR（直近30日の全件。3件未満は件数不足）を分けて確かめる。
各runは`gh api --paginate "repos/$repo/actions/runs/$run_id/attempts/1/jobs?per_page=100"`の初回のjobとstepで確かめる。
対象は共通CIを所有し、直下とtoolkitの両方のpytest stepが実行されたrunだけとする（集約jobの結果では確認しない）。
失敗の原因（製品、無関係な試験、原因不明）、jobの時間切れ（上限診断で取消と分ける）、非所有、取消、試験未実行、証拠の欠落を分けて数え、run ID・完全OID・初回のjobとstep・分類根拠を残す。
jobとstepの時刻から準備・試験・保存にかかった時間を記録し、時間切れのrunで未実行のstepを成功に数えない。
不足や原因不明があれば無関係な失敗0件を確認済みとしない（公開は止めない）。

## Windowsの更新を最後まで試す

修正を含む一時複製で`update-dotfiles`を最後まで試す場合は、修正のcommitを認可済みの候補branchへ反映する。
そのcommitのCI `update-dotfiles-upgrade (windows)`（使い捨てのGitHub-hosted Windows runner）が省略されず成功したことを確かめる。
特定の起動条件が要るときは同種の使い捨てrunnerで成立を確かめてから起動し、確かめられなければ見送り、後始末に普段の環境への再適用を使わない。
普段のWindowsで一時複製や別HOMEだけを用意して全工程を起動せず（ユーザー単位の状態を共有し得る）、LinuxのDockerの結果をWindowsの非昇格更新の証拠にしない。
