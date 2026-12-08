---
name: develop-dotfiles
user-invocable: false
description: >
  dotfilesの環境・専用worktree・一時複製・mise状態の準備、変更したatkの起動、依存更新、検証の選定・実行・判定、
  テストの配置・新設・編集・レビュー、テストとCIの所要、統合・公開・push前検証に使う。
  makeのupdate・test・format・setup-browser・setup-pwsh・test-browser、pyfltr・pytestの直接起動、画面の実描画も含む。
  commit type・メッセージ方針・.gitmessageの編集、Claude Code・Codex本体のバイナリ調査、review-sessionの固有資料の特定、
  dotfilesを含むprocess-wi（all-reposのオーケストレーターを含む）の所要目標と完了条件の適用時にも使う。
---

# dotfilesの開発手順

環境準備・検証・commitを行う担当は、本書の操作ごとの判断を先に使い、必要な実装の仕様・操作例・観測値を作業表と各節から選ぶ。
これにより、dotfiles固有の環境・検証・commitの決まりを外さずに、変更を壊さず統合・公開できる。
リリース運用は`release-dotfiles`、配布元と配布先の対応は`dotfiles-repo-layout`が扱う。

## 作業と資料

| 作業・条件 | 参照する資料（事実・操作例） |
| --- | --- |
| worktreeでのmise・uv・atkの動作と環境変数を確認する | `.claude/skills/develop-dotfiles/references/worktree.md` |
| `make update`・`make update-actions`を実行の候補にする | `.claude/skills/develop-dotfiles/references/dependency-update.md`、更新後は本書「変更範囲の検証の値」 |
| `agent-doc-tone`の報告へ対処する | `.claude/skills/develop-dotfiles/references/verification-values-tone.md` |
| 実ブラウザーで確認する操作の試験・起動例・証拠を探す | `.claude/skills/develop-dotfiles/references/browser.md` |
| `atk`のCLIの変更を、commit前に実プロセスで動かして確かめる | `.claude/skills/verify/SKILL.md` |
| Claude Code・Codex本体のバイナリを検索する | `.claude/skills/develop-dotfiles/references/host-binaries.md` |
| commitのtypeを判定する | `docs/development/commit-types.md`（判定例） |
| `/atk-mode review-session`で本リポジトリ固有の振り返りの参照文書（所要時間の目標と振り返りの観点）を読む | Claude Codeでは`~/.claude/docs/session-review-dotfiles.md`、Codexでは`~/.codex/docs/session-review-dotfiles.md`（原本は`.chezmoi-source/dot_claude/docs/session-review-dotfiles.md`） |

## 読込表

| 時点または条件 | 全文読む資料 |
| --- | --- |
| 不変条件のテストの検証対象を探索する時 | `agent-basics:check-execution/references/verification-scope.md` |

## 依存関係の更新

GitHub Actionsのハッシュピンだけなら `make update-actions` を使う。
それ以外の依存には、現行の `Makefile` の `update` と子targetが依頼対象を含む時だけ `make update` を候補にする。
両uvロックの更新後は `ci-deps-check` でコンテナー内の導入を確かめ、 `prek autoupdate`、 `mise lock`、 `pinact` へ進む。
Rustのロックは `Cargo.toml` の制約内で更新し、fmt・clippy・testを実行する。
全体の検証は既定ではCIへ任せる。
手元で全量を実行するかは`agent-basics:check-execution/SKILL.md`「ローカルとCIの分担」の比較で決める。
統合前に全体の結果が要る時は本書「実行の記録と検証範囲」の手順4に従う。

## ホスト本体のバイナリの検索

公式資料と提供元のIssueで判断できない挙動は、実体のバイナリの検索で補う。
検索対象のパスを解決し、件数は `rg` の固定文字列検索、前後の文は検索文字列をエスケープした正規表現で取得する。
前後の文の出力はmanaged-tempへ保存してから読む。
タイムアウトと該当なしを区別し、件数が少なければ文字列テーブルとJavaScriptソースの両方の一致を調べるために `-m` で制限せず全件を保存する。
検索例は `.claude/skills/develop-dotfiles/references/host-binaries.md` にある。
公式資料・Issue・バイナリの観測を合わせ、`agent-basics:bugfix/SKILL.md`「場面ごとの確かめ方」に沿って原因・回避策を判断する。

## 所要時間と完了条件

本リポジトリのWIは、選定（取り込み）から、そのWIを含む公開の反映検収までを原則180分以内に収める。
時間目標を見直す時は原則2（`agent-basics:quality-principles/references/qcd.md`）に従う。
別cwdのall-reposのオーケストレーターにも適用する。
WIの選定はprocess-wiが担う。

各WIの実装・必要な品質確認と、そのWIを含む公開のCI・反映を検収した時点を計測の終点とする。
選定と統合は公開待ちでも続ける。
着手後は選んだ全件と必要な品質工程を保ち、完遂する。
目標と反映検収までの実績を比べ、超過した工程と原因を記録する。
繰り返す遅れや削れる負担のうち、改善策があり未登録の問題をAWIにする。
既存WIが扱う問題はそのWIへ追記する。
進行中の残件にも有効な改善は、必要な品質を保った上で、追加の作業と短縮できる待ちを比べて着手時機を決める。

レーン数の上限と費用の要件は`agent-toolkit:process-wi/SKILL.md`「レーン分けと配分」が定め、本書では変えない。
その枠内で配分と順序を比べ、独立準備・先行レビュー・共有検証と成功再利用により、選んだ仕事を効率よく処理する。
同じホストで把握している方式・性能の全量比較も共有実行枠を占める有限資源として配分に含める。
この処理のオーケストレーター（単回実行ではprocess-wiのメイン）が起動する計測は必須検証と重ならない時間へ置く（本書「検証コマンドの実行」）。
別セッションが起動元の計測は制御できるとみなさず、その計測の担当と合意した空き時間で行う。
内部担当の読み取り・実装・レビューを合わせた同時数Cは資源・サービス・総費用から選ぶ。
マシン全体で作業中の委譲先の数は、役割を問わずagents_serverの上限（`atk config`の`agents_concurrency`。初期値は論理CPU数×1.5）で起動時に制限されるため、レーン担当と評価用担当を含めた合計がこの上限を超えるCを見込みに使わない。
進行中の30分点検では、残量・実測速度・待ち・依存を比較し、上限内で構成を見直す。
計測範囲は`.chezmoi-source/dot_claude/docs/session-review-dotfiles.md`「セッションの所要時間目標」に従う。

振り返りでWI処理の所要を比較する時は、`docs/development/design-session-review-materials.md`「所要分析の基準値」を使う。

## コミットメッセージ方針

共通のメッセージ方針を変える時は、エージェント向けの方針とGit入力時の案内の両方へ反映する。
原本と配布先の対応は `.claude/skills/develop-dotfiles/references/commit-message.md` にある。

## atk serveの画面と実ブラウザー

- 端末ごとの比較・編集は1端末1行にし、端末の切替ドロップダウンで代用しない。
  一覧のフィルター、狭幅での移動、作成先を1つ選ぶ入力は端末別の比較と区別する。
  CLIと画面の表示値と表示条件をそろえ、件数・状態・案内は操作する対象の近くに置く。
  取得失敗では影響する対象と取れる操作を示す。
- WIファイル名だけを太字にせず、詳細題名は本文以上のサイズにし、狭幅の折り返しで状態や閉じる操作を覆わない。
  同じ役割の部品は既存の配置・余白・文字階層を使い、実装前とユーザビリティレビューで通常幅・狭幅を同種画面と比べる。
- ページや区画の操作ボタンと端末ごとの入力欄は右端に配置し、左は見出しと読む情報に使う。
  狭い幅の一覧へ戻るボタンのような移動の操作は除く。
- 設定の行は意味の近い項目を隣に並べ、別系統の設定と分ける。
  例えば、engine-orderは各`*_model`の候補のうちどのエンジンを優先するかを選ぶ設定であり、`*_model`と同じ系統に属する。
  設定画面では、engine-orderの行を最後の`*_model`の行の直後に置く。
- 最初から隠すと判断や操作が速くなる長い内容だけを折り畳む。
  常に使う操作や短い情報を折り畳まず、題名や操作の行へまとめる。
- 表は列ごとの典型的な長さで幅を割り当て、短い値は長文の列の幅を奪わないよう別の列の補足へまとめる。
  同時に値を持たない列は1列にまとめる。
- 同じアカウントを使う複数の端末の値は、端末ごとの区画に分けず1つにまとめて示し、合算できない時は理由を添える。
- UI・ブラウザー経由のサーバー処理・静的資産・実ブラウザーテストを変えたら、 `make test-browser` と同条件で影響操作を確かめる。
  試験の対応と起動例は `.claude/skills/develop-dotfiles/references/browser.md` にある。
  代表操作をテストの入力とassertionへ対応付け、表示と最終の保存結果を区別して検収する。
  レーンではブラウザー受入の手順を使い、全量と統合の判定はCIの `browser-e2e` に任せる。
  Linuxの実ブラウザー試験は、手元とCIで文字幅をそろえるため、共有ブラウザーの起動時にCIと同じ固定のフォント（`agent_toolkit/_testing/browser_fonts.py`）を取得してホストのキャッシュへ置き、そのフォントだけで描く。
  取得できない時は試験が理由と取得のコマンドを示して失敗するので、ネットワークに接続できる状態でそのコマンドを実行してから再実行する。
  `make setup-browser`と`make setup-pwsh`は端末所有者が実行する初期セットアップであり、エージェントは端末のシステム設定を認可なく変えない。
  前提の不足を検知したら、認可済みの使い捨て環境があればそこで同じ試験を実行し、無ければ変更をpushしたbranchの既存CI（`browser-e2e`）で確かめる。
  代替できず、導入をユーザーだけが行える場合に限り、不足する前提と未実施の検証項目を報告して導入を依頼する。
- 手動描画は空の一時領域と空きポートで前景起動し、importの前にホームと状態を隔離する。
  WI・索引・計画・セッション記録とキャッシュ・計測ログの実体を確かめ、領域外のパスや実リモートを拒否する。
  CLIでは本番と同じ設定解決で現行・旧形式の設定も一時領域に閉じる。
  Web Pushとホストを操作する週次処理を起動せず、試験アプリでは合成データと代替操作を使う。
  時刻表示を変えたら資料のように前日・日付またぎ・冷却を含むデータで確かめる。
  描画はブラウザーツールか既存のPlaywrightで観測し、終了と回収はrun-commandsで行う。
- 失敗時はpytest末尾かCI job要約の「ブラウザー試験の失敗」から初回失敗箇所と証拠の所在を読み、 `failure.txt` と `*-trace.zip` で操作を調べる。

## 文書の語調の診断

`agent-doc-tone` の報告では `.claude/skills/develop-dotfiles/references/verification-values-tone.md` の終了状態と閾値を参照し、指す対象が文脈から明確でない指示語を対象が分かる語へ変え、不要な否定を肯定形へ直す。
密度の警告は見直しの目安である。
明確な禁止、専門用語、正式名称、引用、検出データと保存形式名は用途を区別して保つ。

## 作業ツリーの準備

1. 恒久環境と回収する検証用の環境を分ける。
   試行用worktreeはrun-commandsで所有と回収条件を登録し、裸の `git worktree add` や通常のファイルコピーで代用しない。
   回収予定の領域はローカル依存の同期だけを行い、CLI導入、bootstrap、Git hook・テンプレート変更は恒久環境に限る。
   試行用worktreeを作った時は、`atk trial-worktree create`が返した`id`を回収まで控える。
   一時複製でWindowsの更新を最後まで試す場合は、本書「Windowsの更新を最後まで試す」を使う。
2. 複製元と異なる `mise.toml` や専用状態領域を使う場合は、作成者が検証前に設定の絶対パスを `mise trust` へ渡す。
   linked worktreeは元checkoutのルートの設定、複製なら複製先を指定する。
   信頼登録は状態ディレクトリ配下へ保存されるため、専用状態領域の利用・信頼登録が許可されなければmiseが要る検証を未実施とし、許可される時は検証にも同じ環境変数を渡す。
   既存登録を上書きする `MISE_TRUSTED_CONFIG_PATHS` は使わない。
3. 信頼登録後にルートの `make sync` を使い、専用のルート `.venv` を `uv.lock` と `.python-version` に合わせる。
   `agent-toolkit/` には別の仮想環境を作らず、miseのツール・shimは別に用意する。
   PyPIの名前解決に失敗し、許可されたローカルキャッシュが使える時だけ `UV_OFFLINE=1 make sync` を試し、後続のuvにも同じ値を渡す。
   GitHubのタグから取得する依存（`pyproject.toml`の`[tool.uv] sources`）も、uvのキャッシュにあることが要る。
   キャッシュ不足・同期不可なら依存する検証を未実施とする。
   Makeの外からuvを起動する時も専用環境を確認する。
4. 変更した `atk` を動かす担当とその委譲先・入れ子の操作へ、対象worktreeの `agent-toolkit/scripts/atk` の絶対パスを渡す。
   `info` のrootを対象に照合し、 `agents_server` を直接動かす時は親子とも通常の世代登録簿と分ける。
   実装の解決順と分離に使う環境変数は `.claude/skills/develop-dotfiles/references/worktree.md` にある。
5. プロセス終了後にrun-commandsの `finish` で回収し、空の領域を削除する。
   無視対象の生成物は一緒に捨て、変更・合成コミットを捨てる時だけ `--discard` を使い、保持理由を解消して再実行する。

## テスト配置

テストの要否は`agent-basics:testing-standards/SKILL.md`、期待値の出所と検証単位は同書「検証単位の選定」に従う。

- テストは対象の近くに置く。
  Pythonモジュールの単体テストは同じディレクトリの`<name>_test.py`とし、文書・設定・スクリプトの実物を読むテストは、そのファイルと同じディレクトリか、対象群を包含する最も近い上位ディレクトリに置く。
  fixtureで入力を組み立てて実装を呼ぶテストも実装の近くに置き、離れた場所に置く場合は置ける最も近い場所を選んで理由が配置から分からない場合はcommit本文に残す。
- 複数の領域にまたがる既存成果物の不変条件を検証するテスト（横断テスト）は`*_invariant_test.py`と名付け、通常の動作テストと別のファイルにする。
  `pyproject.toml`の`pytest-fast-targets`は手動の`pyfltr fast --commands=pytest`で使う。
  `pytest-always-targets`は、pytestを含む通常の`pyfltr`実行にも横断テストを加える。
- 共通ヘルパーは、`pytools/`配下では`pytools/_internal/_test_helpers.py`、リポジトリ直下では`_test_helpers.py`、`scripts/`配下では`scripts/_scripts_test_helpers.py`に置く。
  リポジトリ直下と`scripts/`はどちらも`sys.path`に入るため、モジュール名を重ねない。
  `agent-toolkit/`のテストは配布物の独立のため`pytools/_internal/`を参照せず、共通処理はagent-toolkit-edit「agent_toolkitパッケージの配置と層」のテスト専用パッケージに置く。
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

`agent-basics:check-execution/references/verification-scope.md`「直接影響範囲の類型」で対象を選び、ローカルで実行する範囲の上限は同じ資料の「ローカルとCIの分担」に従う。
手元は変更と直接影響を検証し、網羅はCIに任せる。
変更名から選ばれない試験もあるため、特定した試験を引数へ明記する。
実行コマンド、run_idと終了コード、対象と利用側、統合・CI・公開前の判定、未実施理由と所要超過の判定を対応付け、`agent-basics:check-execution/SKILL.md`「合否の判定」で確かめる。
他の担当が後で読む時は、`agent-toolkit:report-to-user/SKILL.md`「検証結果と実行記録」に従い、開ける結果と対象commit・argvを残す。

- 横断テスト: 全量を確認する`pyfltr`の実行には`pytest-always-targets`で横断テストが加わり、`agent-toolkit/`を含むリポジトリ全体を直下の仮想環境で1回に実行する。
  保存した出力のpytestの終了状態と収集件数を確かめて、横断テストの結果に充てる。
  横断テストだけを実行する形は`uv run --frozen pyfltr fast --commands=pytest`（対象を渡さず、リポジトリルートで1回）である。
  レーンとimplementでは、本書「検証コマンドの実行」の手順6の`--review-static`が`*_invariant_test.py`を全件実行するため、変更範囲の検証で選び直さない。
  同じパッケージ内の複数のモジュールから呼び出し元などを列挙する試験は、名前で選ばれないため、列挙範囲に変更があれば変更範囲の検証に含める。
  そのために通常の動作試験をパッケージごと一律に追加する必要はない。
  直接pytestで切り分ける場合も、同じ影響範囲のテストを指定する。
  前提条件と再検証の手順は`docs/development/audit-records-project-verification.md`に記載されている。
  該当節は「.claude/skills/develop-dotfiles/references/verification.md：変更範囲の検証の値：2026年10月4日」である。
- コミットフックはステージ済みファイルに対し、整形し、軽量なlint、構文チェック、秘密鍵検出を実行する。
  pytestとリポジトリ全体を調べる検査は変更範囲の`pyfltr run`とCIで実行する。
  Rustの`cargo fmt --check`と`cargo clippy`は対象クレートで手動実行するか、CIの`rust-lint`で確認する。
- 重要経路の台帳（`scripts/golden_paths.json`）の`tests`はリポジトリのルートからの相対のnode IDのため、ルートをcwdにして実行する（`agent-toolkit/`をcwdにすると`bin/`配下などが見つからず失敗する）。
- 手順を通す試験: 手順書か、それが呼ぶ実装を変えたら、手順を通す試験を含める。
  試験は`agent-toolkit/agent_toolkit/_atk/process_flow_*e2e_test.py`と`agent-toolkit/agent_toolkit/_agents_server/delegation_flow_e2e_test.py`である。
  手順書は`agent-toolkit/skills/`の`process-wi`・`process-loop`・`exec-review`・`delegate`である。
  呼ばれる実装は、`agent-toolkit/agent_toolkit/_atk/`の`lane*.py`と`wi/`、`agent-toolkit/agent_toolkit/_agents_server/`である。
  `agent-toolkit/skills/atk-mode/scripts/`の選定のスクリプト（`check_selection*.py`・`selection_*.py`）も含む。
- 役割の新設では役割一覧を走査する`scripts/sync_generated_files_test.py`、`start`の公開入力の受理条件の変更では`agent-toolkit/agent_toolkit/_agents_server`全体を対象にする。
- 会話・委譲の環境変数入力を足す時は、`_testing/isolation.py`の共通隔離との対応を`agent-toolkit/session_environment_invariant_test.py`で確かめる。
- WI画面のアセットと擬似DOM: `_atk/serve/static/`の`common.js`、`wi.js`、`wi_*.js`、`index.html`と`_testing/serve_support.py`を変えたら、serveモジュール全体を実行する。
  形は`uv run --frozen pytest -p no:cacheprovider agent-toolkit/agent_toolkit/_atk/serve`である（`static/`の他のアセットは通常の類型で選ぶ）。
  画面試験（`-m browser`）はこの実行にも統合時検証にも入らないため、`_atk/serve/static/`か`browser_*_test.py`を変えたレーンは、統合準備の報告の前に本書「レーンのブラウザー受入」で影響する画面の試験を実行する。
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
  検査はPATH上の`claude`と同じバージョンの`plugin-authoring`の型を一時領域から自動で探す。
  見つからない時は、検査の出力が実行中のセッションのバージョンに応じた次の操作と、使える別バージョンの型のパスを示す。
  一時設定と型はcommitしない。
  モジュールのテストは、同じPATH上の`claude`で`claude plugin test <worktree>/agent-toolkit`を実行する（引数はプラグインのルートで、`agent-toolkit/hooks`を渡すと`hooks/hooks.json`が見つからずエラーになる）。
- CIのコンテナージョブで`uv sync`が読む入力を変えたら`make ci-deps-check`を実行する。
  入力は`.python-version`、`ci.yaml`のmatrixのPythonのバージョンと「ネイティブ依存インストール」ステップ、リポジトリ直下の`uv.lock`と`pyproject.toml`の依存の宣言・`[tool.uv]`である。
  lockだけの更新と、`agent-toolkit/scripts/launch.py`の依存の変更に伴う直下のlockの更新も含む。
  CIと同じイメージ内でmatrixの各バージョンの依存導入と`uv sync`を再現し、手元では作れてもCIで失敗するsdistの問題などをpush前に検知する。
  Dockerが必要で、1バージョンあたり約1分かかる。
  再検証の記録は`docs/development/audit-records-project-verification.md`にある。
  該当節は「.claude/skills/develop-dotfiles/references/verification.md：変更範囲の検証の値：2026年10月18日」である。
- Windowsの実装・fixtureを変え、Linuxで同じ境界を観測できない場合は、本書「push前のチェックとCIだけが実行するチェック」の手順4へ進む。

### pytest分割の所要記録更新

toolkitの3分割かブラウザーE2Eの2分割に偏りがあれば、両方を全件で実行した同じ成功run（developへのpushなど）から、`pytest-toolkit-junit-*`と`browser-e2e-junit-*`のJUnit XMLを全て取得する。
`gh run download`で成果物ごとのディレクトリへ展開した場合は、`.claude/skills/develop-dotfiles/references/verification.md` の操作例で所要記録を作り直し、commitする。

分割前のrunを使う場合は、ブラウザーE2Eの入力を`browser-e2e-junit.xml`の1本にする。
各runnerはCIの中で前のrunを取得せず、同じcommitの記録を使う。
公開後はtoolkitとブラウザーE2Eを別々に評価する。
最長の分割と平均の所要の比を更新前後で比べ、JUnitの試験集合が同じcommitの収集集合と一致し、分割間の重複がないことを確かめる。

## 検証コマンドの実行

段階の選び方と超過時の検討は`agent-basics:testing-standards/references/testing.md`「速度」に従い、所要時間の比べ方は`agent-basics:check-execution/SKILL.md`「読む出力」に従う。
共有枠の対象と具体コマンドは `.claude/skills/develop-dotfiles/references/verification-execution.md` の対応表を使う。

読み取り専用のサンドボックスでは、pytestと枠を使う検証は一時領域と`execution.queue.lock`へ書けず、試験の前に終わる（`No usable temporary directory`、`Read-only file system`）。
この診断を受けたら起動のオプションを変えて再試行しない。
対象のcommitと一致する既存の成功記録を`pyfltr list-runs`で探し、無ければ同じコマンドをホストの承認手段でサンドボックスの外で実行し、承認されなければ理由を添えて未実行とする。

### 短い検証を共有枠の外で進める

短い検証は次の2つの経路で共有枠の外を使い、統合時検証などの長い検証が枠を2つとも持つ間も待たない。
どちらも自動で枠を選び、条件を満たさない実行は通常の枠を使う。

- 少数の試験を指定したpytest: 共通pytestプラグインが、試験ファイルかnode IDだけを5件以下指定し、所要の記録（`agent-toolkit/agent_toolkit/_testing/test_durations.json`）の合計が30秒以下の実行を判定する。
  既定のマーカー選択のまま分割（`--test-shard`）しない実行だけを対象とし、xdistのworkerを使わずに少数の試験専用の枠（ホスト全体で1つ）で動かす。
  `atk run-command`・`verify-command`経由でも同じ判定を使う。
  ディレクトリ、引数なし、ブラウザー・ライブ、分割の実行は通常の枠を使う。
- 少数ファイルの静的検査: `pyfltr run --no-fix --no-always-targets --commands=<ツール> --short-static=<ツール> <ファイル>`で実行する。
  対象は作業ディレクトリ内の通常ファイル8件以下とし、`--commands`の全てを`--short-static`へも並べる。
  dotfilesで指定するツールは、短時間に終わる`ruff-check`と`file-lines`とする（`textlint`は枠外で実行できない）。
  `file-lines`は`pyproject.toml`、`.gitattributes`、`scripts/check_file_lines.py`、`scripts/skill_budgets.json`を対象にすると全体を読むため、それらには使わない。
  成功記録を他の工程へ渡す時は、作業ツリーの環境のpyfltr（既定はLinuxで`.venv/bin/pyfltr`、Windowsで`.venv\Scripts\pyfltr.exe`。専用環境では`UV_PROJECT_ENVIRONMENT`の下）と同じ引数を`verify-command`に渡す（`uv run`で包むとpyfltrの実行と判定しない）。
  `atk run-command`・`verify-command`は外側で共有枠を取らず、枠の判断をpyfltrに任せる。
  引数から条件外と分かる時は、満たさない条件を標準エラーへ1行出し、pyfltrが共有枠を待って実行する。

統合の検証（`scripts/pyfltr_precommit.py --integration`）は通常の枠を使う。
既存の再利用条件、収集だけのpytest、少数ファイルのcommit前静的検査は変えない。

操作例1は `.claude/skills/develop-dotfiles/references/verification-execution.md` にある。

### 実行の記録と検証範囲

シェルからの起動は`agent-toolkit:verify-changes/SKILL.md`「統合実行ツール経由の起動」に従う。
Codexで共有枠を取るpyfltr検証には、枠待ちの結果を回収できるように次の起動形を使う。
呼出元のmanaged-tempに実行専用のprefixを決め、標準出力・標準エラー・終了コードを別々に残す。
操作例2は `.claude/skills/develop-dotfiles/references/verification-execution.md` にある。

実行の引数は検証対象に合わせて渡す。
起動応答を失っても再起動せず、そのprefixの`.exit`、`.err`、`.out`を観測する。
`.exit`が無ければ終了未確定であり、0以外は成功としない。
`.out`の`header`にある`run_id`で必要に応じて同じ実行のアーカイブを照会する。

方式や性能を比べるための全量計測は、変更の受入に必要な検証と分けて扱う。
まず既存の実行記録の再利用と代表対象での比較を選び、全量でしか判断できない比較だけを、自分が担当するWI処理の必須検証と重ならない時間帯に置き、比較を繰り返す場合はその時間帯で直列に実行する。
受入に必要な検証は直列化せず、枠の数・検査対象・成否条件は変えない。

1. 対象を本書「変更範囲の検証の値」で確定する。
   `.venv`を作り直しうるチェック（`uv run --python`や依存の更新など）は同じ仮想環境のパスでは直列に実行し、並行する場合は別の仮想環境のパスを指定する。
2. 修正の条件を選ぶ。
   自動修正は`make format`（`uv run --frozen pyfltr fast`）、調査と計測は`--no-fix`を使う。
   commitの前に通常の実行で整形と生成物の更新を済ませて内容を確定する。
   分岐の効果を確かめる差分は`git diff --no-ext-diff --src-prefix=a/ --dst-prefix=b/`で保存し、`git apply`・`git apply -R`で適用・復元する。
   `diff.noprefix=true`では通常の`git apply`が接頭辞なしのパスを解決できないため、この形を使う。
3. ソースの初回編集でコメント検査を有効にしている場合は、代表ファイル1件だけに既存の `comment-check` を実行する。
   検査が対象へ到達したかと診断の有無を別々に確かめ、違反を直してから同じ書き方を他へ展開する。
   `uv run --frozen python -m pyfltr.comment_check <代表ファイルの絶対パス>`。
   対象の限定に失敗しても全体へ広げず、未実行と診断なしを区別する。
   変更したPythonファイルのコメントは重い検証やcommitの前に `uv run --frozen python -m pyfltr.comment_check <変更したPythonファイル...>` で確かめる。
   commitのhookではコメントと生成物の同期を先に確認し、失敗時は全検証を起動しない。
   静的チェックで修正が見込まれる時は該当チェックを先に実行する。
   最終検証と同じ条件で再利用できる結果まで実行するなら、後続へ引き継ぐargvと成功記録を使う。
4. commitする内容を確定してから、変更範囲の型・lintとpytestを実行する。
   静的チェックを分けた場合、pytestは同じ対象に `--commands=pytest` で実行する。
   失敗を確定したら直して同じ形で実行し直す。
   `develop`・`master`・`main`以外のブランチ（レーンと内部群の作業ブランチ）では`--no-always-targets`を付け、変更ファイルと、変更が壊しうると分かっている試験（本書「変更範囲の検証の値」）を実行する（pyfltr 3.31.0以降）。
   網羅は統合時と`develop`のCIが持つ。
   統合前に候補のCI全体を待つかは、`scripts/ci_candidate.py --required-only`で判定する（本書「統合の最終検証」の手順2）。
   条件に当たらない変更でもCI全体を確かめたい時は、`--required-only`を付けずに`uv run --frozen python scripts/ci_candidate.py`を実行してよい（同じcommitを`develop`へpushした時は、その成功runが再利用される）。
   検証がプロジェクトのmiseツールを使う場合は、`uv run --frozen python scripts/prepare_verification_tools.py --tool <miseの設定名> <実行名> -- <検証コマンド>`で不足したツールだけを導入してから起動する。
5. 失敗の確かめ直しには次の形を使う。
   - 失敗したテストだけは`--only-failed --from-run <初回のrun_id>`で実行する。
     `--from-run`を省いた`--only-failed`は他の作業ツリーを含むホスト全体の直近の実行を参照し、それに失敗が無ければ何も実行せずに終了0となり、自分の失敗が残っていても成功として報告される。
   - 単一のテストは、対象ファイルと必要なら`-k`を渡した直接pytestで確かめ、収集件数が想定と合うかを見る。
   - 直接pytestは、デバッガー、最小再現、環境の切り分けに使える。
     `-o`・`-p`はpytest固有で、`pyfltr run`へ渡すと終了2になる。
     `-o addopts=''`で設定全体を外す場合は`-p no:cacheprovider`も付ける。
     並列化だけを止める場合は`-n 0`を使い、`-p no:xdist`は既存の`-n 4 --dist=worksteal`が認識されずに収集前に終了4となる。
   - リポジトリの外（managed-tempなど）に置いた一時の試験は、リポジトリの`pyproject.toml`の`addopts`とルートの`conftest.py`が読まれず、HOMEなどの隔離が効かない。
     リポジトリのルートをcwdにして`uv run --frozen pytest -n 0 -c pyproject.toml --rootdir . -p conftest <一時の試験の絶対パス>`で起動する（ブラウザー試験は`-m browser`を加える）。
   - 回収予定のレーンで出力を残す場合は、対象ディレクトリが無い状態で `uv run --frozen python scripts/capture_lane_generated.py <hypothesis|statusline|claude-types>` を使う。
     順にpytest、固定のCargo試験、Claude Codeの同梱型の複製を隔離領域で行い、生成した内容を確かめられる記録を作業ツリーへ一緒に置く。
     `hypothesis` は後続の引数をpytestへ渡す。
     既存の出力へ記録を後付けせず、直接起動の出力や生成後に編集したものは保持する。
6. commitする。
   ステージ済みの変更を先にhookと同じ条件で静的検証する時は、操作例で結果を保持する。

   操作例3は `.claude/skills/develop-dotfiles/references/verification-execution.md` にある。

   commitの環境変数 `DOTFILES_PRECOMMIT_STATIC_RECORD` に保存された絶対パスを渡す。
   indexの内容・パス・実効設定が一致する場合は、記録したpyfltrの検査だけを省く。
   prekの独立したフックは実行する。
   commitのフックはステージ済みファイルの軽量な静的検査だけを行う。
   ブランチやdetached HEADの別にかかわらずpytestは実行せず、手順4の変更範囲の検証とCIが担う。
   commit後、初回の実行レビューへ結果を渡す前に、追跡ファイルに未commitの差分がない状態で操作例の `--review-static` を実行し、成功記録を渡す。
   レーンとimplementのどちらも、担当が検証を選ぶかどうかによらずこの関所を通る。
   関所は変更ファイルのlint（textlint、文書量の上限、照合値の検査`verification-sync`を含む）、リポジトリ全体の型検査（ty）、常時対象の横断テスト（`*_invariant_test.py`、統合時検証と同じ`PYTEST_TIMEOUT`の既定60秒）を順に実行する。
   変更ファイルだけの型検査では呼び出し側の不整合を、名前で選ぶ試験では横断テストの崩れを拾えず、push後のCIで初めて落ちていたためである。
   その前に`scripts/removed_names_check.py`が、削除したファイルを含めて撤去・改名した定義名への残った参照を探す。
   元のモジュールを経由する参照（`mock.patch`の対象パスなどの文字列を含む）が残れば止まるので、統合準備の前に直す。
   代用できるのは同じHEADの`--review-static`の成功記録だけで、`pyfltr fast`（textlintを含まない）、`pyfltr run`（照合値を検査しない）、pytestだけの成功では代用できない。
   post-applyの工程表の試験（`pytools/post_apply_steps_test.py`）は常時対象でなく関所では拾わないため、post-applyの工程を変えたら変更範囲の検証で選ぶ。
   レビュー指摘の修正をcommitしたら、統合準備の報告の前に統合入力のHEADで同じ関所を再実行する。

   操作例4は `.claude/skills/develop-dotfiles/references/verification-execution.md` にある。

7. 統合の最終検証は本書「統合の最終検証」に従う。

### レーンのブラウザー受入

レーンの実ブラウザー受入は、変更した操作・共通部品の利用側に関わるファイルかpytestのnode IDを指定する。
ブラウザーを準備済みのworktreeで、全量の`make test-browser`と同じ開発モード、マーカー、検証プラグインを使う。

操作例5は `.claude/skills/develop-dotfiles/references/verification-execution.md` にある。

初回は同じ引数に`--collect-only`を加え、必要な受入シナリオが対象に入ったことを確認する。
レーンは選んだ試験を実ブラウザーで実行する。
全量と統合の判定はCIの`browser-e2e`が持つ。

## テストとCIの所要基準

テストの種類別の改善判断値は `.claude/skills/develop-dotfiles/references/verification-execution.md` にある。

通常の試験はローカルの実時間で1秒未満を目安にする。
pytestは試験が所有するCPUと、待機も含む実時間を別に判定する。

- 計上するのは、setup・call・teardownのテスト実行thread、そのテストが起動したThreadの処理、およびThreadPoolExecutorへ投入した処理（既存poolへの投入を含む）のCPUである。
  他のテストやセッション基盤のthread、子プロセスのCPU、待機の実時間は数えない。
- 初回importと共有heapの旧世代の自動GCを控除したnet CPUが0.5秒以上なら、試験を失敗させず終了時サマリーに警告を出す。
  `pytest.mark.cpu_limit(seconds, reason=...)`で個別の警告ラインを、`call_limit`で試験本体だけの警告ラインを指定できる。
- 手元とCIで同じ判定を使う。
  Windowsでもnetの超過だけで失敗にせず、サマリーとJUnitに結果を残す。
  警告は合否に含めず、その場で直さずにマージまで進めてよい。
  改善が要る試験はAWIを登録し、並行して対応を進める。
- 控除前のgross CPUが`max(10秒, secondsの10倍)`以上なら失敗する。
  `seconds`の既定は0.5秒で、`call_limit`はgrossの判定に使わない。
- ハングはpytest-timeoutで10秒を既定に打ち切る（CIは共有ランナーの遅さを見込み、環境変数`PYTEST_TIMEOUT`で90秒にする）。
  統合時検証（`scripts/pyfltr_precommit.py --integration`）は並行レーンの負荷を見込み、`PYTEST_TIMEOUT`が未設定ならpytestへ[統合時検証の入口](../../../scripts/pyfltr_precommit.py)の`_INTEGRATION_PYTEST_TIMEOUT`（60秒）を渡し、明示した値はそのまま使う。
  レーン担当やimplementの担当など、統合時検証の外で担当が直接起動する検証（変更範囲の検証、全体の実行）でも、同じ値を`PYTEST_TIMEOUT`に指定する。
  正常時にも既定を超える試験は、先に短縮を検討し、実境界の検証に時間が必要なら`pytest.mark.timeout`で個別に指定する。
  個別の値は手元の所要から決める。
  `PYTEST_TIMEOUT`か`--timeout`の指定がある環境では、試験の共通プラグインがそれより短い個別の値をその値まで引き上げるため、CIの遅さに合わせて個別の値を足したり上げたりしない。

CI workflowの全体の改善判断値は、対象HEADの実行開始から必須ジョブの終了までの実時間10分とする。
以前の同workflowの成功実績8〜9分へ約1〜2分の余裕を持たせた値であり、キュー待ちと人間の承認待ちは分ける。
公開の担当とPRの検収の担当は成功時も比べ、律速ジョブの準備・本体・終了処理の内訳を検証記録へ残し、10分を超えたら原因を調べる。

`ci.yaml`・`audit.yaml`・`release-statusline.yaml`の各ジョブの`timeout-minutes`は遅延を失敗として検出する上限であり、10分の改善判断値と別に扱う。
同じジョブ（OS・行列・所有の有無）の直近60 runの正常完了（スキップ・取消・失敗を除き、実処理のstepを実行したもの）の最大所要時間に、その50%と60秒の大きい方を加えて分単位に切り上げる。
結果を集約するジョブは自身の開始から終了までだけを数え、先行ジョブの待ちを含めない。
60 runに正常完了が無いか少ないジョブは、それより前の同じ定義の正常完了で補い、補った範囲を変更記録に残す。
ジョブの構成を変えた場合と律速の処理を短縮した場合は、変更後の正常完了の実績から算出し直す。

pytestの分割間で所要に偏りがあれば本書「pytest分割の所要記録更新」で記録を更新する。

## 統合準備での行数検査

マージするレーンの担当は、候補を確定して準備完了を返す前に、候補の作業ツリーで比較先の完全OIDを指定した行数検査の成功記録を用意する（`.claude/skills/develop-dotfiles/references/verification-publishing.md` の操作例）。
候補HEAD・比較先・引数が一致する成功記録が既にあれば、その`record_path`を準備完了の返却で受理する担当へ渡し、入力が変わった時だけ実行し直す。
受理する担当は `record_path` の原本で `git_head` が統合入力HEAD、`git_status` が空配列、`wrapper_exit_code` と `child_exit_code` が0であることを確かめる。
比較先は、現在の統合先の完全OIDを入れた `--` の後の引数列を `argv_digest` と照合して確かめる。
上限・例外は統合時と同じとし、合成後の検査を準備の検査で代えない。

## 統合の最終検証

統合時とpush前に手元で回す検証は、`agent-toolkit:publish-changes/SKILL.md`「検証とCI」手順3の比較で選ぶ。
本節と次の2節は、dotfilesでその比較に使う事実と、事実が変わらない間の既定の選択を示す。

- `atk lane integrate`は、Git統合を伴う統合のたびに統合時の検証（`scripts/pyfltr_precommit.py --integration`）を実行し、同じHEADの成功を再利用しない。
  仕様と所要の観測は`.claude/skills/develop-dotfiles/references/verification-publishing.md`「統合時の検証の実装と観測」にある。
  変わったファイルのlintと、直接importする試験・不変条件の試験を含む。
- 統合の後に`develop`へpushしたcommitのCIが全体を検証し、developを追跡するホストはCI成功の後に`update-dotfiles`で反映する。
  `develop`のCIの失敗はホストを壊さず、修正をレーンで次のpushへ入れる。

1. 統合する担当は、統合先の最新内容へ追随した候補をcommitし、process-wiの統合条件を満たして`atk lane integrate`を実行する。
   manifestの`verification`（`atk lane integrate`は空を受け付けない）には、統合時の検証が覆わないレーン固有の検証（受入の操作、統合時の検証が選ばない試験など）を渡し、無ければ変更ファイルに当てる最も軽い検査（文書だけの変更なら文書のlint）を渡す。
   同じ候補HEADで済んだ成功は`verification_records`で再利用する。
   統合許可を求める前に`atk lane integrate --check-only`を実行し、出力の`project_verification`にある統合時の検証を候補の作業ツリーで先に実行するかは、比較で選ぶ。
   先に実行すると統合時の検証の所要（同資料の観測で約36〜1626秒）とCPUを2回払い、省くと統合時の検証だけが行う検査（`verification-sync`など）の失敗を統合許可の後に直すため再レビューと再許可が要る。
   生成物、設定、統合時の検証だけが行う検査の対象を変えた候補では先に実行し、レーンの変更範囲の検証が統合時の検証の対象を覆った候補では省き、選んだ理由を引き継ぎ記録へ残す。
   レーンが加えた差分（`git diff --name-only <統合先の完全OID>...HEAD`）のファイルが`.claude/skills/*/SKILL.md`のfrontmatterの`verifies`に当たる時は、この比較に依らず`integration_ready`の報告の前に次を済ませる。
   そのスキルの網羅検査を再実行して性質を確かめ、`uv run --frozen pyfltr verification-sync --update <スキルのパス>`で`verified-digest`を更新してcommitする。
   その候補で`uv run --frozen python scripts/pyfltr_precommit.py --review-static <統合先の完全OID>`を実行する。
   これは`pyfltr ci`が全スキルの記録を照らす、統合時の検証と同じ`verification-sync`の照合を含み、不一致なら記録値とスキルのパスを示して終了1になる。
2. 統合準備完了の前に、レーンの作業ツリーで`uv run --frozen python scripts/ci_candidate.py --required-only <統合先の完全OID>`を実行する。
   統合先からの変更が、200件以上、`.github/`か`scripts/ci_*.py`、性能検査の基盤、Windowsだけで動く経路のいずれかに当たれば候補のCI全体（約11分）を待ち、失敗したら同じレーンで直してから報告する。
   当たらなければpushせずに終了0で返るので、候補のCIを待たない。
   待つ間に統合先が進んで候補へmergeし直したら、新しいHEADで同じコマンドを再実行する（CIの成功を再利用できるのは同じcommitだけである）。
   条件は統合時の検証が実行しない検査（Windowsの試験、ワークフローの形の試験、性能の基点比較）に当たりやすい変更で、根拠は`docs/development/design-release-verification.md`にある。
   候補のCIを待った時は、当たった条件を統合準備の記録へ残す。

### 合成直後の短い検査

複数レーンを合成した直後（`agent-toolkit:delegate/roles/lane-integration.subagent.md`「複数レーンの集約」手順2）と、競合を解いた後の統合時の検証の前に、次を実行する。
失敗したら統合時の検証を始めずに直す。

```sh
uv run --frozen python scripts/check_file_lines.py --integration-base <統合先の完全OID>
uv run --frozen python -E scripts/sync_generated_files.py && git diff --exit-code
PYTEST_TIMEOUT=60 uv run --frozen pytest -q -n 4 skill_reference_form_invariant_test.py agent_toolkit_reference_invariant_test.py agent_toolkit_reference_headings_invariant_test.py agent-toolkit/agent_toolkit/_hooks
```

合成後はcommitのhookを通らないため、生成物の同期は生成し直して差分が出ないことで確かめる。
見出し参照の不変条件の試験は移った節への参照の切れを、`_hooks`の試験は通知の本文と受入条件・試験の期待値に書いた参照文字列のずれを検出する。
所要は2026年12月8日の高負荷時の実測で生成物の同期が約6秒、pytestが約2分（`_hooks`が約4,500件）で、統合時の検証（約25分）より短い。

## 公開前の検証

リリース方式は`develop`へのpushと全体CI、`release-dotfiles`によるCI成功済みPRの`master`へのマージとする。
既存の公開用checkoutは反映後の最初のpushより前に `make install-plugin-version-hook` でバージョン検査を導入する。

`develop`へは統合後すぐにpushし、CI全体はpushの後に並行させる。
push前に手元で広域の検証を重ねず、pushしたcommitのCIを根拠にする。
レーンと統合で同じtreeに済んだ検証は、公開の担当が繰り返さない。
リリースの候補は`.claude/skills/release-dotfiles/SKILL.md`「手順」のとおり、push CIが成功した`develop`のcommitから選ぶため、`develop`のCIの失敗はリリースを止めない。

1. `rust/claude-statusline/`に変更があれば、`.claude/skills/release-dotfiles/SKILL.md`「前提: statuslineのバージョン」に従う。
2. 本書「push前のチェックとCIだけが実行するチェック」の手順を実行する。

## push前のチェックとCIだけが実行するチェック

push前の検証は`agent-toolkit:publish-changes/SKILL.md`「検証とCI」に従う。
次の手順2・3のチェックはCIのpyfltrが無効にしており（`claude-plugin-validate`は`claude` CLIをCIへ安定して導入できないため、commit `e65d480537`）、欠陥がCIを通ってホストへ届くため、既定ではpush前に手元で回す。
実処理は約2秒と約13秒で、所要の多くは共有の実行枠の待ちである（2026年12月7日、負荷平均17〜20）。
同じtreeで成功済みのチェックは省き、成功記録の所在を返す。

1. `make sync`で仮想環境を`uv.lock`と`.python-version`へ合わせる。
2. 生成型を前提とする`function-hooks-types`を単独で先に実行する（`uv run --frozen pyfltr run --commands=function-hooks-types`）。
   型が未展開で止まったら（検査コマンドの終了コード2。pyfltrの`command`レコードの`rc`で、pyfltr全体の終了コードは1）、出力が示す操作を取って同じコマンドを再実行する。
3. CIのpyfltrで無効にしている残りのチェックのうち、CIのジョブが実行しないものを実行する。
   CIとローカルの担当は `.claude/skills/develop-dotfiles/references/verification-publishing.md` の一覧で照合する。

   ```bash
   uv run --frozen pyfltr run --commands=claude-plugin-validate
   ```

   `statusline-version`はCIのジョブが、`plugin-version`はリリースPRのCIと`scripts/release_dotfiles.py prepare`が確かめるため、手元では実行しない。
   検証結果を確かめてから公開へ進む。
4. Windowsの分岐の実装、公開ランチャー、テストの入力・配置・共有fixtureを変え、同じ結果を手元で観測できない場合は、認可済みの候補branchの既存CIで、公開branchへ反映する前にWindows側を確かめる。
   Linuxで模した判定値と実Windowsの保証の分け方は`agent-basics:testing-standards/SKILL.md`「プラットフォーム分岐の検証」に従い、Linuxで完全に観測できる変更はローカルの検証と通常のCIで終える。

Windows実機のテストにはテスト側へ `windows` markerを付ける。
CIの領域選択を変える時は、選ばずに成功とした結果と判定の失敗・出力の欠落を分け、必須check名と失敗の伝播を保つ。
Pythonのpytest・lint、完全導入と更新の検証には領域の選択を当てない。

## CI試験の初回結果を確認する

対策を含む最初のOIDと反映日時を記録し、GitHub Actionsの`CI`を`develop`へのpushとPRに分けて取得する。
各run IDに`gh api --paginate "repos/$repo/actions/runs/$run_id/attempts/1/jobs?per_page=100"`を使い、`run_attempt`が増えても初回のjobとstepを使う。
対象の実行は、共通CIを所有し、直下とtoolkitの各pytest stepが実際に実行されたrunとする。
集約jobの結果だけでは、試験の実行を確認しない。
`develop`は対策後の対象実行の新しい方から20件、PRは対策後かつ直近30日の対象実行を全件集計する。
PRが3件未満なら件数不足とし、pushと合算しない。

製品の失敗、製品と無関係な試験失敗、原因不明、jobの時間切れ、非所有、取消、試験未実行、証拠の欠落を分けて数える。
jobの時間切れはjobログの上限診断で通常の取消と分け、試験のCPU超過とは数え方を分ける。
jobとstepの時刻から準備・試験・保存にかかった時間を記録し、時間切れ時に未実行のstepを成功に数えない。
run ID、完全OID、初回job・step、失敗の分類根拠を残し、不足や原因不明がある時は無関係な失敗0件を確認済みとしない。
この観測の不足だけでは候補の公開を止めない。

## Windowsの更新を最後まで試す

修正を含む一時複製で `update-dotfiles` を最後まで試す場合は、修正のcommitを認可済みの候補branchへ反映し、そのcommitのCI `update-dotfiles-upgrade (windows)` を使う。
使い捨てのGitHub-hosted Windows runnerで対象checkoutのHEADへ更新し、ジョブが省略されず成功したことを確認する。
特定の起動条件が必要なら、同種の使い捨てrunnerで更新を起動する前にその条件の成立を確認する。
使い捨てrunnerか必要な起動条件を確認できない場合は、起動を見送る。
成否を問わずrunnerの破棄で終え、普段の環境への再適用は後始末に使わない。

普段のWindowsで、一時複製や別HOMEだけを用意して全工程を起動しない。
chezmoiの設定・適用先だけでなく、WinGetなどのユーザー単位の状態も共有し得る。
LinuxでDockerを使った結果は、Windowsの非昇格更新の証拠にしない。
