from __future__ import annotations

import json
import pathlib
import shutil
from typing import Any

import pytest

import agent_toolkit.agents_server_mcp as entry_script
from agent_toolkit._agents_server import agent_operations, launch_requests
from agent_toolkit._common import task_documents
from agent_toolkit._common.next_action import NEXT_ACTION_PREFIX
from agent_toolkit._testing import manager_conversation
from agent_toolkit._testing.agents_server_support import (
    _REAL_PLUGIN_PREFLIGHT,
    _actionable_message,
    _manager_with_fake,
    _recording_candidates,
    _use_real_plugin_preflight,
    _write_failing_uv,
)

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


def test_preflight_covers_plugin_launch_commands() -> None:
    plugin_root = pathlib.Path(entry_script.__file__).resolve().parent.parent
    launch_words: set[str] = set()

    def collect(node: Any) -> None:
        if isinstance(node, dict):
            command = node.get("command")
            if isinstance(command, str) and command.strip():
                launch_words.add(command.removeprefix("cd / && ").split()[0])
            for value in node.values():
                collect(value)
        elif isinstance(node, list):
            for value in node:
                collect(value)

    for name in (".mcp.json", ".mcp.codex.json", "mcp.json", "hooks/hooks.json"):
        collect(json.loads((plugin_root / name).read_text(encoding="utf-8")))

    assert launch_words
    assert launch_words <= {command[0] for command in launch_requests.PREFLIGHT_COMMANDS}


@pytest.mark.asyncio
async def test_start_rejects_cwd_where_plugin_commands_fail(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    _use_real_plugin_preflight(monkeypatch)
    _recording_candidates(monkeypatch)
    bin_dir = tmp_path / "bin"
    _write_failing_uv(bin_dir)
    monkeypatch.setenv("PATH", str(bin_dir))
    workdir = tmp_path / "work"
    workdir.mkdir()
    async with _manager_with_fake("codex") as (manager, backend):
        manager_conversation.use(monkeypatch, manager)

        with pytest.raises(ValueError) as raised:
            await agent_operations.start(str(workdir), mode="explore", prompt="調査")

        message = _actionable_message(raised.value)
        assert f"cwd={workdir}" in message
        assert "command=uv --version" in message
        assert "exit_code=1" in message
        assert "not trusted" in message
        assert "`mise trust`" in message
        assert not backend.start_calls
        assert not manager.sessions


@pytest.mark.asyncio
async def test_start_reports_path_check_when_plugin_commands_are_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    _use_real_plugin_preflight(monkeypatch)
    _recording_candidates(monkeypatch)
    empty_bin = tmp_path / "bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    async with _manager_with_fake("codex") as (manager, backend):
        manager_conversation.use(monkeypatch, manager)

        with pytest.raises(ValueError) as raised:
            await agent_operations.start(str(tmp_path), mode="explore", prompt="調査")

        message = _actionable_message(raised.value)
        assert "実行ファイルが見つからない" in message
        assert "PATH" in message.split(NEXT_ACTION_PREFIX, 1)[1]
        assert not backend.start_calls


def test_preflight_passes_where_plugin_commands_succeed(tmp_path: pathlib.Path) -> None:
    if shutil.which("uv") is None or shutil.which("uvx") is None:
        pytest.skip("uvまたはuvxが未導入")
    _REAL_PLUGIN_PREFLIGHT(str(tmp_path))


def test_every_parent_contract_has_one_input_section() -> None:
    contracts = task_documents.role_documents(launch_requests.plugin_root.SERVER_PLUGIN_ROOT, ".parent.md")
    assert contracts
    for contract in contracts:
        assert launch_requests._input_section(contract) in {"入力", "渡す入力"}, contract
