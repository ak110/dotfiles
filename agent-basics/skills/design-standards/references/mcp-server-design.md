# MCPサーバーの設計指針の仕様資料

MCPサーバー設計（`agent-basics:design-standards/references/runtime-services.md`「MCPサーバーの設計指針」）で参照する一次資料の索引を示す。
対象は現行仕様`2026-07-28`（`2025-11-25`以前との互換は`basic/versioning`の「Backward Compatibility」）とする。

- 仕様（`https://modelcontextprotocol.io/specification/2026-07-28/`配下）: `server/tools`、`schema`、`server/resources`、`server/prompts`、`basic/transports`
- 開発元の推奨とホスト資料: MCP公式「Security Best Practices」、Anthropic「Writing effective tools for agents」
- ホスト拡張資料: Anthropic「Introducing advanced tool use」、Claude Code「Connect Claude Code to tools via MCP」
- 公式プラグイン`mcp-server-dev`（[GitHub公開ツリー](https://github.com/anthropics/claude-plugins-official/tree/main/plugins/mcp-server-dev/skills)）: `tool-design`・`server-capabilities`・`auth`・`remote-http-scaffold`
- 同プラグインの配備・拡張資料: `deploy-cloudflare-workers`・`build-mcpb`・`build-mcp-app`
