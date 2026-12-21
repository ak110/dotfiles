# アーキテクチャ: ホスト別配布とOpenCode

構成はソースと生成処理から読み、本書には構成を選んだ理由と、ホストの仕様を確かめた記録だけを置く。
全エージェントへ常に読み込ませる規範ファイルを配らない決定は[規範の配送の設計記録](design-hosts-rules-delivery.md)にある。

## Codex向けの生成物

Codex 0.154.0はプラグイン導入時にsourceをsnapshotするため、`agent-toolkit-codex/`は相対シンボリックリンクを含めず、実行資源を通常ファイルとして含める。
作業ツリーの`.agents/plugins/marketplace.json`は開発用の`ak110-dotfiles-development`を公開する。
通常更新が登録する`.local-plugin-marketplace/`は正規の`ak110-dotfiles`を公開し、プラグインIDを分ける。
作業ツリーを開くだけで正規IDのcacheを置き換えないためである（[公開の設計](design-hosts-plugin-lifecycle.md#ローカル導入用marketplaceの公開)）。

Codexは`.codex-plugin/plugin.json`が指すMCP設定の`${PLUGIN_ROOT}`を展開せず、相対の`cwd`だけをplugin rootから解決する。
`cwd`のないserverは会話のcwdで起動する（Codex 0.170の`codex-mcp/src/plugin_config.rs`で確認）。
そのためCodex向け`agents_server`は`cwd`をplugin rootに固定し、Claude Code向けの`${CLAUDE_PLUGIN_ROOT}`展開をCodexの起動契約へ流用しない。

## 導入の形態

既存の外部参照を維持するため、`install-claude.sh`・`install-claude.ps1`と`docs/guide/claude-code-guide.md`の名前は変更しない。
対応形態はagent-basics単体とdotfiles全体の2つで、dotfilesを入れないローカル端末へagent-toolkitだけを導入する経路は持たない。
agent-toolkitのクラウド（`install-claude-cloud.sh`）、claude.aiとCowork、公開マーケットプレイスへの掲載は維持する。

## OpenCodeの対話ホストへの導入

OpenCodeはフックを登録しないため、`agent-toolkit.md`には入口のスキル`agent-toolkit-atk-mode`を読む案内と、plugin rootとスキル名の対応だけを置き、規範の本文は載せない。
既存のグローバル`AGENTS.md`とClaude互換規範の読み込み順位、provider・permission・mcpなどの値は保ち、MCP登録とTS hook移植は導入の範囲に含めない。
ホストが定める検出と読込の契約は[skills](https://opencode.ai/docs/skills/)と[rules](https://opencode.ai/docs/rules/)にある。
