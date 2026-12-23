"""CodexとClaudeの委譲先を非同期MCPとして公開するagents_serverの起動スクリプト。

MCPホストの設定（`mcp.json`など）が`scripts/launch.py`を通して本ファイルのパスを起動する。
`launch.py`は、引数のない起動を軽い中継（`_agents_server.mcp_door`）に替え、
中継が必要な時だけ`--serve`で本ファイルを動かす。  pyfltr: allow-comment
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="CodexとClaudeの委譲先を非同期MCPとして公開する。")
    parser.add_argument(
        "--check-dependencies",
        action="store_true",
        help="Claude Agent SDKの依存を読み込み、optionsを構築できることを確かめる。",
    )
    parser.add_argument("--serve", action="store_true", help="中継を通さず、標準入出力でMCPのツールを提供する。")
    args = parser.parse_args(argv)
    if args.check_dependencies:
        from agent_toolkit._agents_server import mcp_tools

        return mcp_tools.check_dependencies()
    from agent_toolkit._agents_server import mcp_worker

    return mcp_worker.main()


if __name__ == "__main__":
    raise SystemExit(main())
