"""mcp_toolsのstartupの契約を検証する。"""

from __future__ import annotations

# テストでは共有状態とバックエンドの内部境界も直接検証する。
import logging
import os
import pathlib

import pytest

import agent_toolkit.agents_server_mcp as entry_script
from agent_toolkit._agents_server import child_environment, launch_requests, mcp_tools
from agent_toolkit._agents_server import claude as claude_backend
from agent_toolkit._common import log_files, mcp_environment, state_paths

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


def test_main_strips_conversation_context_before_backend_start(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(launch_requests, "_HANDOFF_SESSION", None, raising=False)
    monkeypatch.setattr(child_environment, "_INHERITED", {})
    for name in mcp_environment._NON_INHERITABLE_NAMES:
        monkeypatch.setenv(name.upper(), "parent-session")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "test-token")
    observed: dict[str, str] = {}

    def check_dependencies() -> None:
        observed.update(os.environ)

    monkeypatch.setattr(claude_backend, "check_dependencies", check_dependencies)
    assert entry_script.main(["--check-dependencies"]) == 0
    assert not {name.casefold() for name in observed} & mcp_environment._NON_INHERITABLE_NAMES
    assert "ANTHROPIC_AUTH_TOKEN" not in observed
    inherited = child_environment.inherited(observed)
    assert inherited["ANTHROPIC_AUTH_TOKEN"] == "test-token"
    assert not {name.casefold() for name in inherited} & mcp_environment._NON_INHERITABLE_NAMES
    assert launch_requests._HANDOFF_SESSION == ("parent-session",)


def test_main_strips_launcher_venv_from_child_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """起動処理が後続工程より前に、起動元ツールの仮想環境を`VIRTUAL_ENV`と`PATH`から取り除く。"""
    venv_root = "/tmp/agents-server-environment"
    monkeypatch.setenv("VIRTUAL_ENV", venv_root)
    monkeypatch.setenv("PATH", os.pathsep.join([f"{venv_root}/bin", "/usr/local/bin", "", "/usr/bin"]))
    observed: dict[str, str | None] = {}

    def check_dependencies() -> None:
        observed["virtual_env"] = os.environ.get("VIRTUAL_ENV")
        observed["path"] = os.environ.get("PATH")

    monkeypatch.setattr(claude_backend, "check_dependencies", check_dependencies)
    assert entry_script.main(["--check-dependencies"]) == 0
    assert observed["virtual_env"] is None
    assert observed["path"] == os.pathsep.join(["/usr/local/bin", "", "/usr/bin"])


def test_dependency_check_cli_does_not_start_mcp(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[bool] = []
    monkeypatch.setattr(claude_backend, "check_dependencies", lambda: calls.append(True))
    monkeypatch.setattr(mcp_tools.mcp, "run", lambda **_kwargs: pytest.fail("MCPを起動してはいけない"))

    assert entry_script.main(["--check-dependencies"]) == 0
    assert calls == [True]


def test_dependency_check_cli_propagates_failure(monkeypatch: pytest.MonkeyPatch) -> None:

    def fail_check() -> None:
        raise ImportError("claude-agent-sdk is unavailable")

    monkeypatch.setattr(claude_backend, "check_dependencies", fail_check)
    with pytest.raises(ImportError, match="claude-agent-sdk is unavailable"):
        entry_script.main(["--check-dependencies"])


def test_main_persists_startup_and_exit_diagnostics(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(claude_backend, "check_dependencies", lambda: None)

    assert entry_script.main(["--check-dependencies"]) == 0

    log_path = tmp_path / "agents-server.log"
    content = log_path.read_text(encoding="utf-8")
    assert "agents_serverを起動します: mode=check-dependencies" in content
    assert "agents_serverが正常終了しました: mode=check-dependencies" in content
    handlers = logging.getLogger("agent-toolkit.agents-server").handlers
    assert not any(isinstance(handler, log_files.LogFileHandler) for handler in handlers)
