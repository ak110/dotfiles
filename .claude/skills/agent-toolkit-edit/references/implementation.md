# パッケージの実装とCLI

守る結果: 導入先環境でコマンドが確実に起動し、CLI出力・パッケージ層・設定・権限の公開契約が一貫して保たれる状態にする。

## 新規CLI公開時の疎通確認

配布するプラグインで新しいCLI、コマンド、ラッパースクリプトを公開するときは、エンドユーザーの環境で起動できるまでの導入手順をWIの`## 反映内容と反映先`に書く。
対象は、インストールスクリプト、post-applyの処理、PATHの通し方、bash補完の登録、Windows用のペアファイルの作成である。
対象の環境は`docs/development/architecture.md`「対象環境とスクリプトの配置」にある。
プラグインの`bin/`の実際の配置先はバージョン付きのキャッシュディレクトリになる。
dotfilesのエンドユーザーは`.bashrc`のPATHの追加で、このパスの構造を意識せずに実行できるようにする。

## atkの実行結果出力

- サブコマンドを新設・変更する前に、誰が何を確かめ、結果を受けて次に何をするかを決める。
  人が実行するコマンドでは、結果・差・要判断の項目・選択の影響・次の操作を、内部キーやデータ形式の解読を求めずに伝える。
  適用前の比較と適用済みの結果を区別し、値の削除・上書き・他ホストへの同期などは実行を選ぶ前に示す。
- 同じコマンドを機械も使う場合は、既存の機械出力と終了コードを保つ。
  人向けの表示は標準出力を指定して `is_human_terminal(sys.stdout)` で選ぶ。
  エージェント環境とパイプ・リダイレクトでは機械向けの既定を保ち、端末からも `--json` などの明示指定で取得できるようにする。
  一方で設定画面へのデータ供給など機械専用のコマンドは、パース破壊を防ぐため出力を混ぜず、人向けのコマンドを別に案内する。
  人の端末、エージェント、リダイレクト、明示指定のうち公開契約が区別する条件をテストする。
- 画面とコマンドに判定や件数を出す時は、動作を決める関数の結果を表示し、同じ条件を表示の側で計算しない（表示の側の写しは動作とずれ、表示を見た担当が判断を誤るため）。

- 表記揺れによる機械判定の誤動作を防ぐため、`atk`のサブコマンド出力は接頭辞文字列を直接書かず`agent-toolkit/agent_toolkit/_atk/outcome.py`の接頭辞と区分を使う（未登録は`atk_help_test.py`が検出する）。
- 機械消費側のノイズを防ぐため、出力する行は実行結果・失敗と警告の詳細・次の操作に限定し、装飾文は出さない。
- 末端のサブコマンドの登録か区分を変えたときは、子プロセスの標準出力が成功のメッセージより先に出る場合も含め、結果の行が区分に応じた出力先と順序に従うことをテストで確かめる。
- 設計の目的と見送った代替案は`docs/development/design-cli.md`「結果行と出力に含める情報」にある。

## agent_toolkitパッケージの配置と層

- 層チェックのすり抜けを防ぐため、`agent-toolkit/agent_toolkit/`直下には外部から絶対パスで解決する公開スクリプト（`hook.py`、`atk.py`、`agents_server_mcp.py`、`wait_ci.py`）だけを置き、先頭に`_`を付けず内部実装は責務別サブパッケージへ置く。
- リモートで動く`atk_serve_plans_remote_helper.py`と`atk_serve_sessions_remote_helper.py`は、`agent-toolkit/scripts/`直下の公開スクリプトとして置く。
  両ヘルパーは同じチェックアウトの`agent_toolkit`を`sys.path`経由で読み、SSH接続先には標準ライブラリと`platformdirs`、`watchdog`だけがあるため、両ヘルパーが読むモジュールもこれらだけに依存させる。
- 実装モジュールは`_common`、`_git`、`_plan`、`_review`、`_atk`、`_agents_server`、`_hooks`のサブパッケージに置く。
  循環依存を防ぐためこの順を依存階層とし、importは後の層から前の層または同一層内に限定する（逆方向が必要な共通処理は前の層へ切り出す）。
  新しいモジュールはそれを読む主体のサブパッケージに置き、hook以外からも使うモジュールは`_hooks`以外の層に置く。
  例外は、起動の判定と担当の記録を`_atk`が`_agents_server`から受け取る口（`_atk/launch_admission_port.py`・`_atk/runner_records_port.py`）だけで、使う時に`importlib`で読み込む。
  起動スクリプトに取得元を登録させると、`atk.py`を通らずに始まるプロセス（定時の仕事など）で登録が漏れて失敗するためである。
  サブパッケージの順のチェックは文字列の読み込みを検出しないので、ほかの箇所では同じ書き方をしない。
- `_atk`の中は2層にする。
  上層は、レーン（`lane*.py`）、process-loopの常駐（`loop/`）、画面（`serve/`）で、残りの全部（`wi/`、`managed_temp/`、`loop_state/`、`ssh/`、直下のほかのモジュール）を下層とする。
  下層から上層は呼ばない（試験を除き、関数の中のimport・遅延読み込み・型の注釈だけのimportも同じ）。
  - 下層と上層の両方が使う処理は下層へ置く。
    常駐の記録・設定・稼働の照会は`loop_state/`、SSHの接続とSSH先のatkの操作は`ssh/`、レーンへの割当の登録の読み書きは`wi/assignments.py`にある。
  - 下層のコマンドが上層の処理を要する時は、起動する`atk.py`が関数を引数で渡す（`atk agents-exit-session`のレーンの回収、`atk wi process-loop`の引数の登録）。
- 直下の公開スクリプトと`agent-toolkit/skills/*/scripts/`は全層をimportできるが、hook層の肥大化を防ぐため`_hooks`のimportは`hook.py`だけに限定する（共用モジュールは前の層へ置く）。
- 配布先での開発依存欠落エラーを防ぐため、テスト専用ヘルパーは`_testing`に置き、importは`*_test.py`・`conftest.py`・`_testing`内だけに限定する。
- サブパッケージの中では絶対importを使う。
  階層をチェックする`scripts/check_script_imports.py`は相対importを解析しないため、相対importはチェックから外れる。
- 標準ライブラリの遮蔽バグを防ぐため、モジュール名は接頭辞を除いて組み込み名や標準ライブラリ名に重ねず役割が分かる名前を付ける。
- テストの配置は`.claude/skills/develop-dotfiles/references/verification.md`「テスト配置」に従う。
- agent-toolkitの中でGitを起動するときは`agent_toolkit._git.command.run`を使う（`text=True`で渡した文字列の`input`も、UTF-8のバイト列として子プロセスへ渡る）。
- 保存済みの計画とAWIを読む共通の解析（見出し・表・計画メタ情報・原因分析の行頭語）と、`atk wi add`が原因分析の`再発:`の行を確かめるチェックは`agent-toolkit/agent_toolkit/_plan/structure/`にある。
  現行の計画の成果物契約は`agent-toolkit/skills/process-wi/references/lane.md`「複数のWIの一覧を作る時」が定める。
  解析の追加では、見出しの親子、コードブロック、段落と表の構文境界をテスト入力へ加える。

## 設定キーとWIのfrontmatterを増やす判断

検証結果のファイル（`agent-toolkit:exec-review/SKILL.md`「検証結果の書き方」）と`実行レビュー`の判定に、元の要求、既存の値や既定の動作で足りない理由、実際に読む処理を示す。
設定は`agent-basics:design-standards/references/data-contracts.md`「エンドユーザー接点と公開インターフェース」に従う。
WIのfrontmatterは履歴保持・オフライン参照・外部契約など保存の必要性と保持期間・移行要否を確かめ、二重管理の不整合を防ぐため元の情報源から再計算できるだけの項目は設けない。
既存の読取契約が同値の保存を求める場合は不整合防止のため元の情報源と値が一致するかを確かめ、異なる値を通さない。

消費箇所と理由がそろうことは次の試験で調べる。
レビューでは記載の有無で必要とみなさず、既存値を使う案と比べる。

- 設定キー: `agent-toolkit/agent_toolkit/_atk/setting_key_inventory_invariant_test.py`
- WIのfrontmatter: `agent-toolkit/agent_toolkit/_atk/wi/frontmatter_key_inventory_invariant_test.py`

| 対象 | 設けない例 | 必要な例 |
| --- | --- | --- |
| 設定キー | 既存の`agents_concurrency`と異なる選択を生まない別名を足す。 | `agents_concurrency`はユーザーが端末の処理能力に合わせて同時起動数を変える。 |
| WIのfrontmatter | `priority`から読める緊急かどうかを別の真偽値として保存する。 | `cooldown_until`は再起動後も着手を待つ期限を読むために保存する。 |

## 起動と依存の準備

- agent-toolkitのCLI、hook、MCPサーバーは次の形で起動する。

  ```sh
  uv run --cache-dir <plugin root>/.launch-uv-cache --no-config --no-project --python 3.15 python <plugin root>/scripts/launch.py <対象>
  ```

  外側のuvは配布rootの専用キャッシュを使い、更新後のuvキャッシュの全消去を待たず、起動ごとの一時キャッシュも作らない（理由は`docs/development/operations-update.md`）。
  `launch.py`は標準ライブラリだけでプラグインのrootとデータ領域を解決し、準備済みの共有環境のPythonで対象を起動する。
- 依存の準備は次のコマンドで行う。

  ```sh
  uv run --cache-dir <plugin root>/.launch-uv-cache --no-config --no-project --python 3.15 python <plugin root>/scripts/launch.py --prepare agent_toolkit/atk.py
  ```

  依存の宣言と固定内容、Python、OSとアーキテクチャの組み合わせが未準備のときに実行する。
  別のworktreeを指すときの`<plugin root>`は、そのworktreeの`agent-toolkit`の絶対パスにする（rootは`launch.py`の配置か`--project`の指定から解決し、cwdを変えただけでは切り替わらない）。
- 登録済みの`skills/*/scripts/`のスクリプトは、`atk run-script`で同じ環境から実行する。
  SSH接続先で動く`atk_serve_*_remote_helper.py`だけはプロジェクト環境なしで単独起動するためPEP 723宣言を保つ。
- 仮想環境の二重生成を防ぐため、`agent-toolkit/`の実行依存は`scripts/launch.py`冒頭のPEP 723メタデータへ一元化し、`agent-toolkit/`直下には`pyproject.toml`と`uv.lock`を作らない。
  変えたら`uv lock --script agent-toolkit/scripts/launch.py`で`launch.py.lock`を更新し、リポジトリ直下の`pyproject.toml`の`[project] dependencies`へ同じ表記で含める。
  整合は`agent_toolkit_dependencies_invariant_test.py`が確かめる。
  配布先でのModuleNotFoundErrorを防ぐため、開発用依存は直下の`[dependency-groups] dev`だけに持たせてagent_toolkitの本番コードからはimportしない（`scripts/check_script_imports.py`が検出する）。

## 常駐CLIと自動起動の判定入力

常駐のCLI（`atk wi process-loop`など）の待機と期限、hookからの自動起動、外部の返却の受理を実装・変更するときは、局所の処理の成立と、呼び出し元の目的の成立を分けて判定する。
既存の待機・起動・受理の処理で欠陥を検出して復旧できるかを次の観点で調べる。
足りない場合だけ、監視や履歴の追加による効果と運用費を比べる。

- 待機と期限: 処理を起こすイベント、期限を延ばして起動を許す業務上の事実（対象への投入など）、待機全体の上限を分ける。
  対象外の入力と途切れない入力列を与えたときに、期限が対象の事実だけで動き、呼び出し元へ戻って開始条件、中断、周期の処理を判定し直せるかを比べる。
- 自動起動の集約: イベントの受付と高コストの処理の開始、処理すべき記録と今回起動する条件を分ける。
  単独、連続、同時のイベント列で、目的の集約単位と実際の起動回数を比べ、起動を抑える条件には保持する記録と後続の処理の機会を対応付ける。
- 外部の返却の受理: エージェントや別プロセスの返却は、今回の対象に関わる欠落と不正だけを失敗にし、対象外の記載は記録して除く。
  局所の検証の失敗で常駐全体を止めるかは、その入力が影響してよい範囲から決め、同じ会話や状態を使い回す継続の回も入力列に含めて比べる。

## MCPサーバー識別子とホスト別ツール名

- ホスト間のツール名修飾の不整合を防ぐため、MCPサーバー識別子はハイフンを使わずアンダースコアで構成する。
- MCPのツール名は、Claude Codeでは`mcp__plugin_<plugin-name>_<server-key>__<tool>`、Codexでは`mcp__<server-key>__<tool>`と修飾される。
  hookの正規表現のmatcher、権限設定、文書のツール名の一覧は、実行するホストの表記で別々に書く。

## プラグイン内リソースの参照書式

- エンドユーザーの環境で実行するパス（`hooks.json`の`command`、エージェントやスキルの本文の実行コマンドの例など）は`${CLAUDE_PLUGIN_ROOT}/<相対パス>`で書く。
  rootは導入先で決まるため、リポジトリ相対のパスはエンドユーザーの環境で解決に失敗する。
  各ファイルの役割を説明するだけの参照は、リポジトリ相対のパスでよい。
- 別のプラグイン（agent-toolkitからagent-basicsなど）の資料は、配布時にバージョンごとの別のディレクトリへ置かれて相対パスでは届かないため、読込表でも本文でも`agent-basics:`か`agent-toolkit:`で始まる論理名で指す。
  `agent_toolkit_reference_delivery_invariant_test.py`が、所有プラグインのrootの外を指す相対パスを拒否する。
- Agent PluginsのMCP定義をCodex向けに変換するときは、`args`、`cwd`、`env`の`${CLAUDE_PLUGIN_ROOT}`を`${PLUGIN_ROOT}`へ置き換える。

## 権限設定の配置

- すべてのエンドユーザーに共通の権限設定は、`share/claude_settings_json_managed*.json`に書き、`pytools/_internal/update_claude_settings.py`が`~/.claude/settings.json`へ反映する。
  特定のホストか本リポジトリだけの設定は、リポジトリ直下の`.claude/settings.local.json`（Gitの管理外）に置く。
  読み取り専用のコマンドには、引数を指定しない`Bash`の許可ルールを使う。
- auto modeの許可ルールの文面は、`agent-basics:agent-hook-design/references/hook-implementation.md`「カスタムルール記述の注意点」に従う。
- 秘匿ファイルの読み取りを禁じる`permissions.deny`は`share/claude_settings_json_managed*.json`に書かず、そのファイルがある各プロジェクトの`.claude/settings.json`に置く。
  ディレクトリを含まないglob（`Read(*.key)`など）は任意の深さに一致し、すべてのプロジェクトのディレクトリの探索で確認のダイアログを出すためである。
  globの一致の仕方は`agent-basics:agent-hook-design/references/hook-implementation.md`「PermissionRequest」にある。
- プラグインの有効化は、永続設定への追記で済むなら`share/claude_settings_json_managed*.json`の`enabledPlugins`に書く。
  起動時の不要なCLI呼び出しを防ぐため、事前CLI操作が必須のプラグインだけを`pytools/_internal/install_claude_plugins.py`のauto一覧に入れる。

## 保存済みの計画の読み取り

現行の計画の必須項目は`agent-toolkit:process-wi/references/lane.md`「複数のWIの一覧を作る時」に従う。
後方互換を維持するため、保存済みの旧形式計画は`atk serve`の表示と参照だけに使い、構造チェックの対象にしない。

## atk serveの静的資産

表示の一貫性崩れを防ぐため、全画面を`agent-toolkit/agent_toolkit/_atk/serve/static/app.css`のトークンと共通スタイルで組み、画面独自の配色や未装飾の既定要素を残さない。
シェルと表示名は[共通スタイルと表示名](../../../../docs/development/design-serve.md#共通スタイルと表示名)に従う。
`UI/UXレビュー`を起動するときは、この節の参照先を`主要シナリオ`の「保つ設計意図」へ書く。

- 画面ごとの間隔の不統一を防ぐため、間隔・整列・処理中の表示は共有コンポーネントに持たせ、画面固有CSSではどの層でも書かない。
  手順は`.claude/skills/develop-dotfiles/references/browser.md`「画面の作成と検収」、自動チェックは`agent-toolkit/agent_toolkit/_testing/serve_layout_guard.py`にある。
  共有コンポーネントのファイルは`app.css`・`app_ui.css`・`app_ui_parts.css`・`app_markdown.css`・`app_events.css`である。
  レイアウト崩れを防ぐため画面固有CSSで共通シェルの高さ・文字サイズを上書きせず、スタイル漏出を防ぐため本文装飾は`.markdown-body`内へ限定する。
- 共通処理（SSEの購読、一覧の差分描画、警告、ドロワーなど）は`common.js`に置き、画面ごとの差分を引数で渡す。
  `index.html`からESモジュールとして読み、リクエスト固有の値は`serve-bootstrap`などのJSONブロックから取る。
