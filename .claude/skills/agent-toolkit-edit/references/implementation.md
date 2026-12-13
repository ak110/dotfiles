# パッケージの実装とCLI

コードを変更する担当は、導入先でコマンドを起動でき、出力や設定の契約を保てるように、対象の節で配置と検証方法を確認する。

## 新規CLI公開時の疎通確認

配布するプラグインで新しいCLI、コマンド、ラッパースクリプトを公開するときは、エンドユーザーの環境で起動できるまでの導入手順をWIの`## 反映内容と反映先`に書く。
対象は、インストールスクリプト、post-applyの処理、PATHの通し方、bash補完の登録、Windows用のペアファイルの作成である。
dotfilesを入れないローカル端末へagent-toolkitだけを導入する経路はないため、対象はdotfilesのエンドユーザーとクラウド（`install-claude-cloud.sh`）である。
プラグインの`bin/`の実際の配置先はバージョン付きのキャッシュディレクトリになる。
dotfilesのエンドユーザーは`.bashrc`のPATHの追加で、このパスの構造を意識せずに実行できるようにする。

## atkの実行結果出力

- サブコマンドを新設・変更する前に、誰が何を確かめ、結果を受けて次に何をするかを決める。
  人が実行する入口では、結果・差・要判断の項目・選択の影響・次の操作を、内部キーやデータ形式の解読を求めずに伝える。
  適用前の比較と適用済みの結果を区別し、値の削除・上書き・他ホストへの同期などは実行を選ぶ前に示す。
- 同じ入口を機械も使う場合は、既存の機械出力と終了コードを保つ。
  人向けの表示は標準出力を指定して `is_human_terminal(sys.stdout)` で選ぶ。
  エージェント環境とパイプ・リダイレクトでは機械向けの既定を保ち、端末からも `--json` などの明示指定で取得できるようにする。
  一方で設定画面へのデータ供給など機械専用の入口は、人向けの入口を別に示し、出力を混ぜない。
  人の端末、エージェント、リダイレクト、明示指定のうち公開契約が区別する条件をテストする。

- `atk`のサブコマンドと出力の行を足す・変えるときは、接頭辞の文字列を直接書かず、`agent-toolkit/agent_toolkit/_atk/outcome.py`の接頭辞と区分を使う（末端のサブコマンドの区分の登録の欠けは`atk_help_test.py`が検出する）。
- 出力する行は、実行の結果、失敗と警告の詳細、次に行う操作に限る。
- 末端のサブコマンドの登録か区分を変えたときは、子プロセスの標準出力が成功のメッセージより先に出る場合も含め、結果の行が区分に応じた出力先と順序に従うことをテストで確かめる。
- 設計の目的と見送った代替案は`docs/development/design-cli-output.md`「atkの結果行の接頭辞と出力先」にある。

## agent_toolkitパッケージの配置と層

- `agent-toolkit/agent_toolkit/`の直下には、配布物の外から絶対パスで解決する公開スクリプト（`hook.py`、`atk.py`、`agents_server_mcp.py`、`wait_ci.py`）だけを置き、名前の先頭に`_`を付けない。
- リモートで動く`atk_serve_plans_remote_helper.py`と`atk_serve_sessions_remote_helper.py`は、`agent-toolkit/scripts/`直下の公開スクリプトとして置く。
  両ヘルパーは同じチェックアウトの`agent_toolkit`を`sys.path`経由で読み、SSH接続先には標準ライブラリと`platformdirs`、`watchdog`だけがあるため、両ヘルパーが読むモジュールもこれらだけに依存させる。
- 実装モジュールは`_common`、`_git`、`_plan`、`_atk`、`_agents_server`、`_hooks`のサブパッケージに置く。
  この順が依存の階層であり、importは後の層から前の層へか、同じ層の中に限る。
  新しいモジュールはそれを読む主体のサブパッケージに置き、hook以外からも使うモジュールは`_hooks`以外の層に置く。
- 直下の公開スクリプトと`agent-toolkit/skills/*/scripts/`のスクリプトは起動スクリプトとしてすべての層をimportできるが、`_hooks`をimportできるのは`hook.py`だけである。
- テスト専用の共有ヘルパーは階層の外の`_testing`に置き、importできるのは`*_test.py`、`conftest.py`、`_testing`の中のコードだけである。
- サブパッケージの中では絶対importを使う。
  階層を検査する`scripts/check_script_imports.py`は相対importを解析しないため、相対importは検査から漏れる。
- モジュール名は、所属を表す接頭辞を除いて、組み込みの名前と標準ライブラリのトップレベル名に重ねない。
- テストの配置はdevelop-dotfiles「テスト配置」に従う。
- agent-toolkitの中でGitを起動するときは`agent_toolkit._git.command.run`を使う（`text=True`で渡した文字列の`input`も、UTF-8のバイト列として子プロセスへ渡る）。
- 構造化文書の共通判定は`agent-toolkit/agent_toolkit/_plan/structure/`にあり、成果物契約は`agent-toolkit/skills/write-plan/references/plan-format.md`が定める。
  判定の追加では、見出しの親子と重複、コードブロック、段落と表の構文境界を共通のテスト入力へ加える。

## 設定キーとWIのfrontmatterを増やす判断

計画の根拠と実行レビューの判定に、元の要求、既存の値や既定の動作で足りない理由、実際に読む処理を示す。
設定は`agent-basics:design-standards/SKILL.md`「エンドユーザー接点と公開インターフェース」に従う。
WIのfrontmatterは、履歴を保つ、元の情報源に接続できないときに読む、外部との契約を満たすなど、値を保存する必要と保持期間、削除・移行の要否を確かめる。
元の情報源から再計算できるだけの項目は設けない。
既存の読取契約が同じ値の保存を求める場合は、元の情報源と異なる値を通さない。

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
  `uv run --cache-dir <plugin root>/.launch-uv-cache --no-config --no-project --python 3.15 python <plugin root>/scripts/launch.py <対象>`
  外側のuvは配布rootの専用キャッシュを使い、更新後のuvキャッシュの全消去を待たず、起動ごとの一時キャッシュも作らない（理由は`docs/development/operations-update.md`）。
  `launch.py`は標準ライブラリだけでプラグインのrootとデータ領域を解決し、準備済みの共有環境のPythonで対象を起動する。
- 依存の準備は次のコマンドで行う。
  `uv run --cache-dir <plugin root>/.launch-uv-cache --no-config --no-project --python 3.15 python <plugin root>/scripts/launch.py --prepare agent_toolkit/atk.py`
  `--prepare`の後ろのtargetは、配布rootの中に起動対象が在ることを確かめるためだけの必須の引数である。
  依存の宣言と固定内容（`launch.py`のインラインメタデータと`launch.py.lock`）、選んだPythonの実行ファイルのパス、OSとアーキテクチャの組み合わせが未準備のときに実行し、同じ組み合わせなら別の配布rootやworktreeでも準備済みの環境を共有する。
  別のworktreeを指すときの`<plugin root>`は、そのworktreeの`agent-toolkit`の絶対パスにする（rootは`launch.py`の配置か`--project`の指定から解決し、cwdを変えただけでは切り替わらない）。
- 登録済みの`skills/*/scripts/`のスクリプトは、`atk run-script`で同じ環境から実行する。
  SSH接続先で動く`atk_serve_*_remote_helper.py`だけは独立したPEP 723スクリプトとして起動するため、PEP 723の宣言を保つ。
- `agent-toolkit/`の実行依存は`scripts/launch.py`冒頭のPEP 723インラインメタデータへ書き、`agent-toolkit/`直下には`pyproject.toml`と`uv.lock`を作らない。
  変えたら`uv lock --script agent-toolkit/scripts/launch.py`で`launch.py.lock`を更新し、リポジトリ直下の`pyproject.toml`の`[project] dependencies`へ同じ表記で含める。
  整合は`agent_toolkit_dependencies_invariant_test.py`が確かめる。
  開発用の依存は直下の`[dependency-groups] dev`だけが持ち、agent_toolkitの本番コードからimportしない（`scripts/check_script_imports.py`が検出する）。

## 常駐CLIと自動起動の判定入力

常駐のCLI（`atk wi process-loop`など）の待機と期限、hookからの自動起動、外部の返却の受理を実装・変更するときは、局所の処理の成立と、呼び出し元の目的の成立を分けて判定する。
既存の待機・起動・受理の経路で欠陥を検出して復旧できるかを次の観点で調べる。
足りない場合だけ、監視や履歴の追加による効果と運用費を比べる。

- 待機と期限: 処理を起こすイベント、期限を延ばして起動を許す業務上の事実（対象への投入など）、待機全体の上限を分ける。
  対象外の入力と途切れない入力列を与えたときに、期限が対象の事実だけで動き、呼び出し元へ戻って開始条件、中断、周期の処理を判定し直せるかを比べる。
- 自動起動の集約: イベントの受付と高コストの処理の開始、処理すべき記録と今回起動する条件を分ける。
  単独、連続、同時のイベント列で、目的の集約単位と実際の起動回数を比べ、起動を抑える条件には保持する記録と後続の処理の機会を対応付ける。
- 外部の返却の受理: エージェントや別プロセスの返却は、今回の対象に関わる欠落と不正だけを失敗にし、対象外の記載は記録して除く。
  局所の検証の失敗で常駐全体を止めるかは、その入力が影響してよい範囲から決め、同じ会話や状態を使い回す継続の回も入力列に含めて比べる。

## MCPサーバー識別子とホスト別ツール名

- MCPサーバーの識別子はハイフンを使わず、アンダースコアで作る。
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

- すべてのエンドユーザーに共通の権限設定は、配布原本の`share/claude_settings_json_managed*.json`に書き、`pytools/_internal/update_claude_settings.py`が`~/.claude/settings.json`へ反映する。
  特定のホストか本リポジトリだけの設定は、リポジトリ直下の`.claude/settings.local.json`（Gitの管理外）に置く。
  読み取り専用のコマンドには、引数を指定しない`Bash`の許可ルールを使う。
- auto modeの許可ルールの文面は、変化しやすい識別子（サブコマンド名、オプションの完全な綴り、個別ファイルのパス）を列挙せず、操作の種別で書く。
  識別子の改名のたびにルールが外れ、正当な操作が拒否されるためである。
- 秘匿ファイルの読み取りを禁じる`permissions.deny`は共通の配布原本に書かず、そのファイルがある各プロジェクトの`.claude/settings.json`に置く。
  ディレクトリを含まないglob（`Read(*.key)`など）は任意の深さに一致し、すべてのプロジェクトのディレクトリの探索で確認のダイアログを出すためである。
  globの一致の仕方は`agent-basics:agent-document-standards/SKILL.md`「PermissionRequest」にある。
- プラグインの有効化は、永続の設定ファイルへの追記だけで済むときは`share/claude_settings_json_managed*.json`の`enabledPlugins`に書く。
  反映の前にCLIの操作が必要なプラグインだけを、`pytools/_internal/install_claude_plugins.py`のautoの一覧に入れる。

## 構造定数の追随

計画ファイルの見出し、固定のH3、表の行名は、`agent-toolkit/agent_toolkit/_plan/structure/constants.py`の構造定数で定める。

1. 改めるときは構造定数を変え、同じ名前を使う文書を同じ変更でそろえる。
   対象は`agent-toolkit/skills/write-plan/references/plan-format.md`と、`agent-toolkit/skills/delegate/roles/`の`<役割名>.subagent.md`である。
   `docs/development/`の該当する設計資料と`concepts.md`も対象に含む。
   ユーザーの操作か画面の観測結果が変わるときだけ、対応するガイドも直す。
2. 現行の必須項目は`agent-toolkit:write-plan/references/plan-format.md`「処理対象WI一覧の構成」に従う。
   保存済みの旧形式の計画は`atk serve`の表示と参照にだけ使い、検査の対象にしない。

## atk serveの静的資産

全画面を`agent-toolkit/agent_toolkit/_atk/serve/static/app.css`のトークンと共通のスタイルで組み、画面独自の配色やブラウザー既定のままの操作要素を残さない。
シェルと表示名は[共通スタイルと表示名](../../../../docs/development/design-serve-shell.md#共通スタイルと表示名)に従う。
UI/UXレビューを起動するときは、この節の参照先を`主要シナリオ`の「保つ設計意図」へ書く。

- 画面固有のCSSは配置を扱い、共通シェルの高さ・文字サイズを上書きしない。
  本文の装飾は`.markdown-body`へ限定する。
- 共通処理（SSEの購読、一覧の差分描画、警告、ドロワーなど）は`common.js`に置き、画面ごとの差分を引数で渡す。
  `index.html`からESモジュールとして読み、リクエスト固有の値は`serve-bootstrap`などのJSONブロックから取る。
