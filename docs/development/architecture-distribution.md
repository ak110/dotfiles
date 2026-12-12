# アーキテクチャ: ホスト別配布とOpenCode

`agent-toolkit/`はAgent Plugins、Claude Code、Codexが共有するプラグインルートである。
`skills/`の原本を共有し、ホストごとのmanifest、hook、MCP設定を生成する。
全エージェントへ常に読み込ませる規範ファイルは配らず、規範は入口のスキル`agent-toolkit:atk-mode`と手順書が持つ。
OpenCodeの対話ホストには、同じ原本からスキルと入口の起動を求める案内を導入する。

| 対象 | 役割と生成方法 |
| --- | --- |
| `.claude-plugin/plugin.json`・`.mcp.json` | Claude Code向け設定であり、metadataとClaude専用を含むMCP server定義の大元 |
| `plugin.json`・`.mcp.codex.json`・`mcp.json` | Agent Plugins v1向け生成物。大元の設定から共有許可済みserverだけを固定schemaへ写像する |
| `.codex-plugin/plugin.json`・`hooks/hooks.codex.json` | Codex向け生成物。大元の設定から許可済みの要素だけを写像する |
| `agents/`・`hooks/`・`scripts/` | Claude Code・Codex・配布処理が使う固有資源。Agent Pluginsの可搬要素としては扱わない |
| OpenCodeの`skills/`と`agent-toolkit.md` | post-applyが共有スキルと入口の案内をグローバル検出先へ同期する |

新規engineの追加時にホスト導入の要否と理由を判断・記録する手順は、`.claude/skills/agent-toolkit-edit/SKILL.md`が定める。

dotfilesはClaude Code・Agent Plugins向けの`agent-toolkit/`を元にし、Codex向けには`agent-toolkit-codex/`を生成する。
`agent-toolkit-codex/`はAgent Plugins用の直下`plugin.json`と`mcp.json`を除き、`.codex-plugin/plugin.json`、hook、skill、Python実装、lockfileその他の実行資源を通常ファイルとして含む。
Codex 0.154.0はプラグイン導入時にsourceをsnapshotするため、`agent-toolkit-codex/`は相対シンボリックリンクを含めない。
作業ツリーの`.agents/plugins/marketplace.json`は開発用の`ak110-dotfiles-development`を公開する。
通常更新が明示登録する`.local-plugin-marketplace/`内の同名ファイルは正規の`ak110-dotfiles`を公開し、sourceは公開ごとの`releases/<内容のハッシュ>/`配下を指す（[公開の設計](design-hosts-plugin-lifecycle.md#ローカル導入用marketplaceの公開)）。
両方が同じ内容の`agent-toolkit-codex`を参照してもプラグインIDは異なり、作業ツリーを開くだけでは正規IDのcacheを置き換えない。
単体インストーラーのGitHub登録は`.claude-plugin/marketplace.json`と公開されているプラグイン実体だけを取得する。
Claude CodeとAgent Pluginsは引き続き`agent-toolkit/`を参照する。

`atk-hook`はlive sessionが保持する`PLUGIN_ROOT`を優先し、その変数が指すバージョンごとのCodexキャッシュが欠落した場合は、Claude Code側に残る同じバージョンのキャッシュを同じCodex絶対パスへ原子的に復旧する。
同じバージョンがない場合はClaude Codeに導入済みのプラグインからhookを起動し、編集途中のdotfiles作業ツリーは自動fallbackに使わない。
現行バージョンの導入と有効状態の管理はCodex公式CLIへ委ね、古いバージョンの保存管理表は設けない。
共有するCodex hook定義は、ホストが渡す`${PLUGIN_ROOT}/scripts/launch.py`からそのプラグインのhookを起動する。
dotfilesが生成する`agent-toolkit-codex/`のhook定義は、個人binの`atk-hook`を安定した起動コマンドにし、dotfilesの更新処理（`install_codex_plugins.py`）は`codex plugin add`より先にこのコマンドを配置する。

Codexは`.codex-plugin/plugin.json`が指すMCP設定の`${PLUGIN_ROOT}`を展開せず、相対の`cwd`だけをplugin rootから解決する。
`cwd`のないserverは会話のcwdで起動する（Codex 0.170の`codex-mcp/src/plugin_config.rs`で確認）。
Codex向け`agents_server`は`cwd`をplugin rootに固定し、Claude Code向けの`${CLAUDE_PLUGIN_ROOT}`展開をCodexの起動契約へ流用しない。

既存の外部参照を維持するため、`install-claude.sh`・`install-claude.ps1`と`docs/guide/claude-code-guide.md`の名前は変更しない。
対応形態はagent-basics単体とdotfiles全体の2つで、dotfilesを入れないローカル端末へagent-toolkitだけを導入する経路は持たない。
`install-claude.sh`・`install-claude.ps1`は`--basics-only`（`-BasicsOnly`）でagent-basicsだけを導入し、付けない起動は何も変更せず終了コード2で止まる。
agent-toolkitのクラウド（`install-claude-cloud.sh`）、claude.aiとCowork、公開マーケットプレイスへの掲載は維持する。
dotfilesを入れた端末のagent-toolkitは、dotfilesの更新処理が設定する。

| 導入方法 | マーケットプレイス | 設定対象 |
| --- | --- | --- |
| 単体インストーラー（`--basics-only`） | Gitマーケットプレイス`ak110/dotfiles` | Claude CodeとCodexのagent-basicsだけ |
| dotfiles `post_apply` | ローカル生成物 | 双方のagent-toolkitとagent-basics、共有`agents_server` MCP、`atk`、Codex向け`AGENTS.md`（個人用の規範の埋め込み）と共有リンク、OpenCode向けスキルと入口の案内 |

## スキルの廃止と移設

11月19日の構成変更では、内部用の`wi-standards`と`user-confirmation-and-report`を廃止し、内容を責務の合うスキルへ移した。
`refine-prompt`と`review-external-writes`は当時、入口`atk-mode`の手順書へ移した。
11月30日の更新では両スキルを再び独立させた。
`add-awi-by-user`・`review-session`・`export-session`などの作業も、この更新から入口で名指しする形と同名のスキルを直接起動する形を使える。

## OpenCodeの対話ホストへの導入

`pytools/_internal/install_opencode_toolkit.py`は、OpenCode CLI導入後のfullモードの後処理として動く。
`skills/agent-toolkit-<名前>/`と`skills/agent-basics-<名前>/`へスキル本体と付属資源をコピーする。
独自スキルは保持し、専用の所有markerがある配布先だけで更新・廃止した資源を同期する。
`agent-toolkit.md`には`atk-auto`境界の内側に、作業の前と会話の圧縮の後に`agent-toolkit-atk-mode`のスキルを読む案内と、plugin rootとスキル名の対応だけを置き、規範の本文は載せない。
既存設定の`instructions`へは専用の`agent-toolkit.md`だけを追加し、OpenCodeはフックを登録しないため、この案内が入口の起動を求める。
例えば`agent-toolkit-atk-mode`を`skill`ツールで読める。
グローバル`AGENTS.md`とClaude互換規範の読み込み順位、既存のprovider・permission・mcpなどの値を保持する。
この導入はMCP登録とTS hook移植を含まない。
ホストが定める検出と読込の契約は[skills](https://opencode.ai/docs/skills/)と[rules](https://opencode.ai/docs/rules/)にある。
