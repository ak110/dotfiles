# プラグインの定義元と配布経路

定義元は各プラグインの `.claude-plugin/plugin.json` と `.claude-plugin/marketplace.json` の同名エントリである。
導入後の取得先には、バージョンを含むplugin cache directoryと配布物の複製がある。

marketplaceは、agent-basicsだけを導入する`install-claude.sh --basics-only`・`install-claude.ps1 -BasicsOnly`がGitHub参照型として登録する。
以後は`chezmoi apply`の事後処理がローカルディレクトリ参照型（絶対パス）に保ち、GitHub型が残っていても移行する。
Codex向けの生成物`agent-toolkit/.codex-plugin/plugin.json`と`.agents/plugins/marketplace.json`は、prekから動くpyfltrの`sync-generated-files`が毎回再生成する。
Codexのhook定義は、`pytools/_internal/codex_plugin_manifests.py`が許可リストから生成する（手動では`scripts/sync_codex_plugin_manifests.py`を使う）。
許可リストは`pytools/_internal/codex_hook_projection.py`にあり、イベント名、matcher、入力契約を検証済みである。
