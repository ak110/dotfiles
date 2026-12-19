# プラグインの定義元と配布経路

守る結果: 定義元の単一情報源から各ホスト向けのマニフェストとキャッシュを整合させ、正しいバージョンで配布・稼働確認できるようにする。

定義元は各プラグインの `.claude-plugin/plugin.json` と `.claude-plugin/marketplace.json` の同名エントリである。
導入後の取得先には、バージョンを含むplugin cache directoryと配布物の複製がある。

marketplaceは、agent-basicsだけを導入する`install-claude.sh --basics-only`・`install-claude.ps1 -BasicsOnly`がGitHub参照型として登録する。
以後は`chezmoi apply`の事後処理がローカルディレクトリ参照型（絶対パス）に保ち、GitHub型が残っていても移行する。
Codex向けの生成物`agent-toolkit/.codex-plugin/plugin.json`と`.agents/plugins/marketplace.json`は、prekから動くpyfltrの`sync-generated-files`が毎回再生成する。
Codexのhook定義は、`pytools/_internal/codex_plugin_manifests.py`が許可リストから生成する（手動では`scripts/sync_codex_plugin_manifests.py`を使う）。
許可リストは`pytools/_internal/codex_hook_projection.py`にあり、イベント名、matcher、入力契約を検証済みである。

## 配布時の採番

タグや公開バージョンの衝突を防ぐため、プラグインの公開用バージョン番号は`.claude/skills/release-dotfiles/SKILL.md`「手順」のrelease branchでのみ更新する。
採番のcommitは`develop`へ直接積まず、リリース後に`atk lane merge-release`で`develop`へ取り込む。
`develop`では、`update-dotfiles`がコミット数を付けたバージョン（例: `2.322.3.123`）でローカル導入用のプラグインを生成する。
Claude CodeとCodexはそこから導入し、新しく起動したagents_serverもローカル導入用のプラグインのバージョンに対応する保持先を使う。

dotfilesの配布プラグインは、リリースworkflowの有無にかかわらず、バージョンを提案するときも確認するときも `operate-ak110-projects` の個人プロジェクト共通方針に従う。

公開済みの`master`とリリース候補を比べ、プラグインのディレクトリ配下に配布差分があれば採番の対象とする。
`*_test.py`だけの差分は除く。
コメント、docstring、文書、誤字、入出力を変えない内部整理の差分も対象とする。
`.chezmoi-source/`のchezmoi配布物、`bin/`のCLIラッパー、`scripts/`の補助スクリプトだけの変更は対象外とし、バージョンを据え置く。
この条件は`scripts/check_plugin_version.py`がmaster向けPRとmasterへのpushの`plugin-version` job、および手元で明示実行するpyfltrの`plugin-version`で検査し、据え置いた差分を失敗にする。

- PATCH（`+0.0.1`）: 不具合修正、hookの改善、検出の調整、文言の修正、既存の見出しの中での規範の補強などの軽微な変更。
- MINOR（`+0.1.0`）: 機能の追加、検出範囲の大幅な拡大、`description`の変更、節の新設などの規模の大きい変更。
- MAJOR（`+1.0.0`）: 意図しない破壊的採番を防ぐためユーザーが明示指示した場合だけ適用し、それ以外はPATCHかMINORを選ぶ（`agent-toolkit:publish-changes/SKILL.md`「バージョンと生成物」）。
- 現行のバージョンが`major.minor.patch`の3数で表せない場合は誤採番を防ぐためプロジェクト固有の対応表かユーザー明示指定があるときだけ適用し、どちらもなければ上げずに判定不能と報告する。

## worktreeでの編集時の注意

作業ツリーで編集した配布物は、配布と再起動の後に稼働中のhookや検査へ反映される（配布経路は冒頭を参照）。
hookが新たに操作を止めた時と、修正の後も同じ事象が出るときは、修正が無効と判断する前に次を確かめる。

1. 操作を止めたホストで、実行時のplugin rootを確かめる。
   導入版を変えた後や保持値が無効なときは、古い保持値を捨て、同じホストの手順で解決し直す。
   - Claude Code: `~/.claude/plugins/installed_plugins.json`の`installPath`を調べる（`~/.claude/plugins/data/`は展開先ではない）。
   - Codex: `agent-toolkit/skills/host-codex/SKILL.md`「Codexのplugin root解決」「agent-basicsの資源解決」に従う。
     世代混在を防ぐため、委譲起動時に指定された配布物パスをそのまま使い最新導入先で置き換えない。
2. 作業ツリーのファイルと稼働中のバージョンのファイルを比べてから、対応を決める。
3. 常駐のMCPサーバー（`agents_server_mcp.py`など）は起動時に読んだモジュールを保持し続けるため、`agent-toolkit/agent_toolkit/`の変更はプロセスの再起動の後に反映される。
   `ps -eo pid,cmd`で起動スクリプトの絶対パスが対象の配布先と一致することを確かめ、`stat -c %Y /proc/<PID>`の起動時刻と対象ファイルの更新時刻を比べる。
   ファイルの方が新しければ、プロセスは修正前のバージョンを保持している。
   別の作業ツリーやplugin rootから起動したプロセスは、修正の後に起動していても修正前の内容を読んでいることがあるため、パスと時刻の両方で判定する。
   ロケール差による誤判定を防ぐため`ps -o lstart=`は比較に使わず`/proc/<PID>`のepoch秒を使う。
4. プロセスが終了済みで実行パスと起動時刻を確かめられない場合は誤帰属を防ぐためバージョンの違いを原因と決めつけず、現行配布先での再現有無だけを結論にする。

## 生成物の同期

プラグインの `.claude-plugin/plugin.json` と `.claude-plugin/marketplace.json` の同名エントリで `version` と `description` をそろえる（`description`は手で同期する）。
次回同期での上書き消失を防ぐため生成物は直接編集せず、生成元を直して`uv run python scripts/sync_generated_files.py`で一括同期する（詳細は`docs/development/operations.md`）。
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
   process-loopのスーパーバイザーは、配布物の更新で自分を再起動し、オーケストレーターを交代させる。
   対話のメインは、`mcp__plugin_agent-toolkit_agents_server__apply_runtime_changes`の`targets`へ`plugins`と`agents_server`から必要な対象を指定して反映を予約できる。
   予約した後は今のターンを終え、プラグインの再読み込みとMCPの再接続の結果を確かめる。
   未反映状態での誤実行ループを防ぐため、受付だけを完了と扱わず次ターンで再読込と再接続の結果を確かめてから進む。

### Codex導入後のrootの再確認

Codexプラグインの導入済みのバージョンを変えた後は、導入済みのバージョンの混在を防ぐため、次の処理で使う資源を次の順で確定する。

1. 保持していたrootの情報を捨て、`agent-toolkit:host-codex/SKILL.md`「Codexのplugin root解決」のmarketplaceを限った照会と抽出で解決し直す。
   marketplaceは`ak110-dotfiles`とし、`installed`から`pluginId == "agent-toolkit@ak110-dotfiles"`を1つに特定する。
   旧版参照を防ぐため起動通知の変更前rootは版変更前の処理だけに使う。
2. 新しいplugin cache directory内のroot・`skills/`・実行スクリプトの実在とmanifestの`version`一致を確かめてから使う。
   不整合なフォールバックを防ぐため確認できなければ未完了として扱い古いrootへ戻さない（`source.path`は配布元でありcache rootには新版のrootを使う）。
3. コンテキスト浪費を防ぐためモデルへ返すのは識別子・marketplace・version・有効状態・解決結果と診断だけに限定し、失敗原因を区別したうえで全一覧は返さない。

## 配布の報告

配布物の同期と検証を終えたら、実施した同期と検証のコマンド・終了コード、反映を予約した場合はその結果を返す。
