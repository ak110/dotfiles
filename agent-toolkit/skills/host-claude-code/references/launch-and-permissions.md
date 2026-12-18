# Claude Codeの起動方法と権限

守る結果: `ant`・`claude -p`・Agent SDKのツール・権限・MCP・設定読込境界を正確に選び、意図しないhook発火や権限漏れを防ぐ。

単発API照会は`ant`、CLIでのファイル・ツール操作は`claude -p`、アプリからのセッション・イベント制御はAgent SDKを選ぶ。

| 判断する項目 | `ant`（Messages API） | `claude -p` | Agent SDK（Python） |
| --- | --- | --- | --- |
| ツールの登録 | リクエスト`tools`（実行は呼出元） | `--tools`で組込選択 | `ClaudeAgentOptions.tools`で選択 |
| 事前許可・権限モード | 権限モード非適用 | `--allowedTools`・`--permission-mode` | `allowed_tools`・`permission_mode` |
| MCP | リクエスト指定のみ（ローカル未読込） | `--mcp-config`（限定は`--strict-mcp-config`） | `mcp_servers`（限定は`extra_args`で`strict-mcp-config`） |
| 設定・hook | 未読込 | `--setting-sources`（`--bare`は別起動形） | `setting_sources`と`hooks` |
| 認証 | API認証 | 通常起動と`--bare`で探索差あり | CLI・プロバイダー・SDK要件に準拠 |

- 事前許可は確認省略であってツール登録除外ではなく、設定読込元指定でも管理側設定が無効になるとは限らない。
  認証探索が変わる害を防ぐため`--bare`は既存起動へ一律追加せず、[CLIリファレンス](https://code.claude.com/docs/en/cli-reference)と[Agent SDKリファレンス](https://code.claude.com/docs/en/agent-sdk/python)で版を照合する。
- CLI・SDK更新の影響検証では秘匿情報流出を防ぐため実ユーザーのホーム・設定・認証情報を複製せず、一時リポジトリのダミー資産とマーカーhook・隔離認証を使う。
  `tools`・`mcp_servers`・`permissionMode`・実読取・hookマーカー有無を起動形ごとに記録し、未実行起動形へ他形の合格を流用しない。
