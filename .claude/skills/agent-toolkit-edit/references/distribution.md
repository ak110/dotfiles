# 配布への反映

`agent-toolkit/`と`agent-basics/`の配布物を変えた時に、生成物をそろえ、配布先に反映したプラグインのバージョンを確かめる手順書である。
原本と生成物の食い違いや反映漏れのまま、dotfilesユーザーへ更新前のプラグインや不具合のあるプラグインが届くのを防ぐ。
対象は`.claude-plugin/marketplace.json`の`plugins[]`に載る各プラグインで、判定と更新はプラグインごとに行う。
本書の「定義元の2ファイル」は、`<プラグインのディレクトリ>/.claude-plugin/plugin.json`と、`.claude-plugin/marketplace.json`の同名のエントリを指す。

| 読者・操作 | 本書で使う節 |
| --- | --- |
| リリース担当が採番の要否と種別を決める | 「判定基準」 |
| 公開するCLIを増やす | 「新規CLI公開時の疎通確認」 |
| 編集した配布物と稼働中の配布物の内容が一致するかを調べる | 「worktreeでの編集時の注意」 |
| 配布物を編集して生成物をそろえる | 「生成物の同期」 |
| 導入したプラグインのバージョンを確かめる | 「marketplace管理」。Codexは「Codex導入後のrootの再確認」も使う |

## 判定基準

プラグインの公開用バージョン番号は、`.claude/skills/release-dotfiles/SKILL.md`「developとmasterのリリース運用」でのみ更新する。
常駐の公開（process-loopの統括が続けて行う公開）では公開担当が対象と種別を決め、自分が所有する準備用worktreeで採番・生成物の同期・検証・commitを行ってから統合する。
手順は`agent-toolkit:delegate/roles/publication.subagent.md`「生成物とpush」にある。
準備用worktreeの所有と排他は`agent-toolkit:process-wi/references/process-wi-lane-resources.md`「書き込み所有権とレーンの境界」にある。
`develop`では、`update-dotfiles`がコミット数を付けたバージョン（例: `2.322.3.123`）でローカル導入用のプラグインを生成する。
Claude CodeとCodexはそこから導入し、新しく起動したagents_serverもローカル導入用のプラグインのバージョンに対応する保持先を使う。

dotfilesの配布プラグインは、リリースworkflowの有無にかかわらず、バージョンを提案する時も確認する時も `operate-ak110-projects` の個人プロジェクト共通方針に従う。
`operate-ak110-projects/references/release-operations.md`「実施」2を読む。
プラグインのバージョン付けはSemVerに従わない。
ほぼ全面的な書き直しや再構築の場合だけMAJORを使い、それ以外は互換性を壊す変更も含めてMINORかPATCHを選ぶ。

公開済みの`master`とリリース候補を比べ、プラグインのディレクトリ配下に配布差分があれば採番の対象とする。
`*_test.py`だけの差分は除く。
コメント、docstring、文書、誤字、入出力を変えない内部整理の差分も対象とする。
`.chezmoi-source/`のchezmoi配布物、`bin/`のCLIラッパー、`scripts/`の補助スクリプトだけの変更は対象外とし、バージョンを据え置く。
この条件は`scripts/check_plugin_version.py`がmaster向けPRとmasterへのpushの`plugin-version` job、および手元で明示実行するpyfltrの`plugin-version`で検査し、据え置いた差分を失敗にする。

- PATCH（`+0.0.1`）: 不具合修正、hookの改善、検出の調整、文言の修正、既存の見出しの中での規範の補強などの軽微な変更。
- MINOR（`+0.1.0`）: 機能の追加、検出範囲の大幅な拡大、`description`の変更、節の新設などの規模の大きい変更。
- MAJOR（`+1.0.0`）: ユーザーが明示的に指示した場合だけ当てる（`agent-toolkit:publish-changes/SKILL.md`「バージョンと生成物」）。
- 現行のバージョンが`major.minor.patch`の3つの数で表せない場合は、プロジェクト固有の対応表かユーザーの明示の指定がある時だけ区分を当てる。
  どちらも無ければバージョンを上げず、判定できないと報告する。

## 新規CLI公開時の疎通確認

配布するプラグインで新しいCLI、コマンド、ラッパースクリプトを公開する時は、エンドユーザーの環境で起動できるまでの導入手順をWIの`## 反映内容と反映先`に書く。
対象は、インストールスクリプト、post-applyの処理、PATHの通し方、bash補完の登録、Windows用のペアファイルの作成である。
プラグイン単体のエンドユーザーが、PATHの追加と環境変数の設定のほかに特別な設定をせずにコマンドを実行できる状態を目標にする。
プラグインの`bin/`の実際の配置先はバージョン付きのキャッシュディレクトリになる。
dotfilesのエンドユーザーは`.bashrc`のPATHの追加で、プラグイン単体のエンドユーザーは`install-claude.sh`・`install-claude.ps1`が置く動的に解決するラッパーで、このパスの構造を意識せずに実行できるようにする。

## worktreeでの編集時の注意

作業ツリーで編集した配布物は、配布の処理と再起動の後に初めて、稼働中のhookと自動チェックへ反映される。
hookが新たに操作を止めた時と、修正の後も同じ事象が出る時は、修正が無効と判断する前に次を確かめる。

1. 稼働中のバージョンを`~/.claude/plugins/installed_plugins.json`の`installPath`で確かめる（`~/.claude/plugins/data/`は展開先ではない）。
   保持していたplugin rootが無効になった時も、このファイルから解決し直す。
2. 作業ツリーのファイルと稼働中のバージョンのファイルを比べてから、対応を決める。
3. 常駐のMCPサーバー（`agents_server_mcp.py`など）は起動時に読んだモジュールを保持し続けるため、`agent-toolkit/agent_toolkit/`の変更はプロセスの再起動の後に反映される。
   `ps -eo pid,cmd`で起動スクリプトの絶対パスが対象の配布先と一致することを確かめ、`stat -c %Y /proc/<PID>`の起動時刻と対象ファイルの更新時刻を比べる。
   ファイルの方が新しければ、プロセスは修正前のバージョンを保持している。
   別の作業ツリーやplugin rootから起動したプロセスは、修正の後に起動していても修正前の内容を読んでいることがあるため、パスと時刻の両方で判定する。
   `ps -o lstart=`はロケールで形式が変わるため、比較に使わない。
4. プロセスが終了済みで実行パスと起動時刻を確かめられない場合は、バージョンの違いを原因と断定せず、現行の配布先で事象が再現するかだけを結論にする。

## 生成物の同期

定義元の2ファイルの`version`と`description`をそろえる（`description`は手で同期する）。
生成物は直接編集せず、生成元を直して`uv run python scripts/sync_generated_files.py`で一括同期する（詳細は`docs/development/operations.md`）。
同期後は`manifest_ssot_invariant_test.py`で定義元の一致を確かめる。

- Agent Pluginsの`plugin.json`・`mcp.json`とCodexのマニフェストは、定義元の2ファイルと`agent-toolkit/.mcp.json`から`scripts/sync_codex_plugin_manifests.py`が生成する。
  整合は`--check`の終了コード（最新0、不整合1、引数誤用2）で判定する。
- Antigravityの`agent-toolkit-agy/`・`agent-basics-agy/`は`scripts/sync_antigravity_plugin.py`が生成し、`post_apply`が`~/.gemini/config/plugins.json`へ登録する。
  `--plugin agent-basics`で品質プラグインだけを生成できる。
  元の名前空間と品質本文を保ち、両配布物の長文スキルを同じ短いSKILL.md・全文資料の生成処理へ通す。

## marketplace管理

ローカルの環境への反映は次の順で行う（バージョンの更新は不要である）。

1. `chezmoi apply`（または`update-dotfiles`）を実行する。
   事後処理は次を行う。
   - `pytools/_internal/install_claude_plugins.py`でClaude Code向けのagent-toolkitを導入・更新する。
   - `setup_codex_links`で、Codex向けのdotfiles固有のスキルと`docs`へのシンボリックリンクを作る。
   - Codexのmarketplaceを登録し、プラグインの導入と更新を終える。
2. Claude Codeを再起動するか、`/reload-plugins`を実行する。
   巡回の統括は自分で再起動せず、公開単位の検収後の交代（`agent-toolkit:process-wi/references/process-wi-all-repos.md`「統括の交代」）で新しい会話が反映済みのプラグインを読み込む。
   対話のメインは、`mcp__plugin_agent-toolkit_agents_server__apply_runtime_changes`の`targets`へ`plugins`と`agents_server`から必要な対象を指定して反映を予約できる。
   予約した後は今のターンを終え、プラグインの再読み込みとMCPの再接続の結果を確かめる。
   再起動と反映の受付を完了と扱わず、確かめていない操作を自動で繰り返さない。

marketplaceは、初回の導入（bootstrap）で`install-claude.sh`・`install-claude.ps1`がGitHub参照型として登録する。
以後は`chezmoi apply`の事後処理がローカルディレクトリ参照型（絶対パス）に保ち、GitHub型が残っていても移行する。
Codex向けの生成物`agent-toolkit/.codex-plugin/plugin.json`と`.agents/plugins/marketplace.json`は、prekから動くpyfltrの`sync-generated-files`が毎回再生成する。
Codexのhook定義は、`pytools/_internal/codex_plugin_manifests.py`がイベント名、matcher、入力契約を検証した許可リストから生成する（手動では`scripts/sync_codex_plugin_manifests.py`を使う）。

### Codex導入後のrootの再確認

Codexプラグインの導入済みのバージョンを変えた後は、導入済みのバージョンの混在を防ぐため、次の処理で使う資源を次の順で確定する。

1. 保持していたrootの情報を捨て、`agent-toolkit:host-codex/SKILL.md`「Codexのplugin root解決」のmarketplaceを限った照会と抽出で解決し直す。
   marketplaceは`ak110-dotfiles`とし、`installed`から`pluginId == "agent-toolkit@ak110-dotfiles"`を1つに特定する。
   起動通知の変更前のrootは、導入済みのバージョンを変える前の処理だけに使う。
2. 新しいバージョンのplugin cache directoryの中のroot、`skills/`、実行するスクリプトの実在と、manifestの`version`と導入済みのバージョンの一致を確かめてから使う。
   確かめられなければ未完了とし、古いrootへ戻さない。
   `source.path`は配布元を示し、cache rootには新しいバージョンのrootを使う。
3. モデルへ返すのは、識別子、marketplace、version、有効状態、解決結果と診断だけにする。
   取得失敗、エントリ不在、1つに定まらない状態、無効化、実体パスの欠落を区別し、全一覧は返さない。

## 返す報告に含める項目

実施した同期と検証のコマンド・終了コード、反映を予約した場合はその結果を返す。
