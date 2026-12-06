# MCPサーバーの設計指針の仕様資料

MCP仕様は現行のバージョン`2026-07-28`がこの索引の対象である。
各リクエストの`_meta`でプロトコルのバージョンを指定し、サーバーの対応バージョンと機能は`server/discover`で取得できる。
初期化を伴うバージョン（`2025-11-25`以前）の相手との互換は、[Versioning and Compatibility](https://modelcontextprotocol.io/specification/2026-07-28/basic/versioning)の「Backward Compatibility」に記載されている。

- 仕様: [Tools](https://modelcontextprotocol.io/specification/2026-07-28/server/tools)、[Schema Reference](https://modelcontextprotocol.io/specification/2026-07-28/schema)、[Resources](https://modelcontextprotocol.io/specification/2026-07-28/server/resources)、[Prompts](https://modelcontextprotocol.io/specification/2026-07-28/server/prompts)、[Transports](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports)
- 開発元の推奨: [MCP Security Best Practices](https://modelcontextprotocol.io/docs/2026-07-28/tutorials/security/security_best_practices)、[Anthropic: Writing effective tools for agents](https://www.anthropic.com/engineering/writing-tools-for-agents)
- 公式プラグイン`mcp-server-dev`の`build-mcp-server/references/`: [tool-design](https://github.com/anthropics/claude-plugins-official/blob/main/plugins/mcp-server-dev/skills/build-mcp-server/references/tool-design.md)（説明・注釈・構造化出力）、[server-capabilities](https://github.com/anthropics/claude-plugins-official/blob/main/plugins/mcp-server-dev/skills/build-mcp-server/references/server-capabilities.md)（進捗通知・中断・elicitation・sampling）
- 同じ配下のリモートHTTPサーバーと配備の資料: [auth](https://github.com/anthropics/claude-plugins-official/blob/main/plugins/mcp-server-dev/skills/build-mcp-server/references/auth.md)、[remote-http-scaffold](https://github.com/anthropics/claude-plugins-official/blob/main/plugins/mcp-server-dev/skills/build-mcp-server/references/remote-http-scaffold.md)、[deploy-cloudflare-workers](https://github.com/anthropics/claude-plugins-official/blob/main/plugins/mcp-server-dev/skills/build-mcp-server/references/deploy-cloudflare-workers.md)
- 採用時の参考になる`mcp-server-dev`のスキル: `build-mcpb`（実行環境を同梱した配布形式）、`build-mcp-app`（チャット画面内に表示するUI）
- ホスト固有: [Anthropic: Introducing advanced tool use](https://www.anthropic.com/engineering/advanced-tool-use)（Claude Developer PlatformのBeta機能）、[Claude Code: Connect Claude Code to tools via MCP](https://code.claude.com/docs/en/mcp)

`mcp-server-dev`は公式マーケットプレイス（`anthropics/claude-plugins-official`）のプラグインである。
有効化しなくても`~/.claude/plugins/marketplaces/claude-plugins-official/plugins/mcp-server-dev/skills/`か[GitHubの同じ配下](https://github.com/anthropics/claude-plugins-official/tree/main/plugins/mcp-server-dev/skills)から読める。
`build-mcp-server`の冒頭の「Anthropic Directory hard requirements」はAnthropic Directoryへ提出するサーバーだけの審査条件であり、読み書きのツール分割の必須化や説明文での行動指示の禁止を含めて本書の推奨から除く。
