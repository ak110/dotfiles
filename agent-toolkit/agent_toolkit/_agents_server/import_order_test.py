"""各モジュールを新しいプロセスで最初に読み込んでも循環importで失敗しないことを確かめる。

同じプロセスの試験は先に読み込まれたモジュールの順序に依存し、起動するモジュールごとの初期化順の循環を見逃す
（2026-11-17、codexを最初に読み込む管理サービスの起動だけが失敗した）。
"""

import subprocess
import sys

import pytest

# 起動経路が最初に読み込むモジュール（管理サービス・転送・MCP・CLI・各backend）。
_ENTRY_MODULES = (
    "service",
    "service_forward",
    "mcp_tools",
    "commands",
    "manager",
    "codex",
    "claude",
    "opencode",
    "antigravity",
)


@pytest.mark.parametrize("name", _ENTRY_MODULES)
def test_entry_module_imports_first_in_a_fresh_process(name: str) -> None:
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", f"import agent_toolkit._agents_server.{name}"],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr.strip().splitlines()[-1] if result.stderr.strip() else result.returncode
