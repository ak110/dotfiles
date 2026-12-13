"""外部のAIクライアント（Geminiなど）からこのPCを操作するMCPサーバーの常駐。  pyfltr: allow-comment

2つのプロセスを、役割`desktop_commander_mcp`のWindowsホストでタスクスケジューラーのタスクが起動する。

- `bridge`（タスク`DesktopCommanderBridge`）: supergatewayが`@wonderwhy-er/desktop-commander`を
  `127.0.0.1:8010`のstreamable HTTPとして待ち受けさせる。
- `proxy`（タスク`McpAuthProxy`）: `server.py`（上流から取り込んだOAuth 2.0の認可とBearerの検証）が
  `127.0.0.1:8020`で受けて`/mcp`を8010へ中継する。

タスクの登録・停止・再開は`pytools/_internal/setup_desktop_commander_mcp.py`と`libexec/desktop_commander_mcp.ps1`が行う。
"""

from pytools.desktop_commander_mcp._launch import main  # noqa: F401  `python -m`の入口の再export
