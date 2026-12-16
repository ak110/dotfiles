# MCPサーバーの設計指針の仕様資料

MCP仕様は現行のバージョン`2026-07-28`がこの索引の対象である。
初期化を伴うバージョン（`2025-11-25`以前）の相手との互換は、仕様の`basic/versioning`の「Backward Compatibility」に記載されている。

- 仕様（`https://modelcontextprotocol.io/specification/2026-07-28/`配下）: `server/tools`、`schema`、`server/resources`、`server/prompts`、`basic/transports`
- 開発元の推奨: MCP公式サイトの「Security Best Practices」、Anthropic Engineeringの「Writing effective tools for agents」
- 公式プラグイン`mcp-server-dev`の`build-mcp-server/references/`: `tool-design`（説明・注釈・構造化出力）、`server-capabilities`（進捗通知・中断・elicitation・sampling）
- 同じ配下のリモートHTTPサーバーと配備の資料: `auth`、`remote-http-scaffold`、`deploy-cloudflare-workers`
- 採用時の参考になる`mcp-server-dev`のスキル: `build-mcpb`（実行環境を同梱した配布形式）、`build-mcp-app`（チャット画面内に表示するUI）
- ホスト固有: Anthropic Engineeringの「Introducing advanced tool use」（Claude Developer PlatformのBeta機能）、Claude Codeの文書「Connect Claude Code to tools via MCP」

`mcp-server-dev`は公式マーケットプレイス（`anthropics/claude-plugins-official`）のプラグインで、有効化しなくても[GitHubの同じ配下](https://github.com/anthropics/claude-plugins-official/tree/main/plugins/mcp-server-dev/skills)から読める。
審査条件の扱いは`agent-basics:design-runtime-services/SKILL.md`「MCPサーバーの設計指針」にある。
