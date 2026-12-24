import subprocess
import sys

import pytest

_ENTRY_MODULES = (
    "runner",
    "steward",
    "direct",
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
