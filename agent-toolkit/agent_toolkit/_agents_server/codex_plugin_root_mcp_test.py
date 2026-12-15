"""Codexのplugin_root_mcpを検証する。"""

from __future__ import annotations

import contextlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
from typing import Any

import anyio
import psutil
import pytest
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from agent_toolkit._common import plugin_environment, process_identity, service_distribution
from agent_toolkit._testing import late_descendant, service_lifetime
from agent_toolkit._testing.agents_server_tool_contract import EXPECTED_TOOL_NAMES
from agent_toolkit._testing.codex_plugin_support import (
    _REAL_MCP_PREPARE_TIMEOUT,
    _cleanup_entry,
    _real_mcp_environment,
    _stop_mcp_services,
    _wait_mcp_processes,
)
from agent_toolkit._testing.plugin_environment_support import prepare_plugin_environment

# backendの内部境界を直接検証する。

pytestmark = pytest.mark.usefixtures("codex_stable_plugin_roots")


def test_wait_mcp_processes_ignores_stale_alive(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """待機がaliveとして返したidentityも、判定時に終了済みなら残存として扱わない。"""
    with late_descendant.held_process(tmp_path) as held:
        process = psutil.Process(held.pid)

        def _stale_wait(processes: list[psutil.Process], timeout: float) -> tuple[list[psutil.Process], list[psutil.Process]]:

            assert timeout == 3
            held.kill()
            held.wait(timeout=10)
            return [], list(processes)

        monkeypatch.setattr(psutil, "wait_procs", _stale_wait)
        _wait_mcp_processes({process.pid: process})
        assert not process.is_running()


def _copy_plugin_distribution(plugin: pathlib.Path, destination: pathlib.Path) -> None:
    listed = subprocess.run(
        ["git", "-C", str(plugin), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        capture_output=True,
        check=True,
    ).stdout
    for name in set(os.fsdecode(listed).split("\0")) - {""}:
        source = plugin / name
        if source.name.endswith("_test.py") or not (source.is_file() or source.is_symlink()):
            continue
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target, follow_symlinks=False)


@pytest.mark.asyncio
async def test_discovery_does_not_retain_versioned_distribution(
    tmp_path: pathlib.Path,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    plugin = pathlib.Path(__file__).resolve().parents[2]
    version = json.loads((plugin / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))["version"]
    source = tmp_path / "distribution" / version
    for directory in (".claude-plugin", "agent_toolkit"):
        shutil.copytree(plugin / directory, source / directory, ignore=shutil.ignore_patterns("__pycache__", "*_test.py"))
    environment = _real_mcp_environment(tmp_path, tmp_path_factory)
    # pyfltr: allow-comment 試験が失敗・中断しても、実MCPが起動した管理サービスを別プロセスで回収する。
    with service_lifetime.guard(tmp_path / "runtime-state"):
        parameters = StdioServerParameters(
            command=sys.executable,
            args=["-m", "agent_toolkit._agents_server.mcp_discovery"],
            cwd=source,
            env={**environment, "PYTHONPATH": str(source), "PYTHONDONTWRITEBYTECODE": "1"},
        )
        async with stdio_client(parameters) as streams, ClientSession(*streams) as client:
            await client.initialize()
            assert {tool.name for tool in (await client.list_tools()).tools} == EXPECTED_TOOL_NAMES
        assert not (tmp_path / "runtime-state/agent-toolkit/plugin-root-leases").exists()
        assert not list(tmp_path.rglob(".agent-toolkit-plugin-root.json"))


@pytest.mark.timeout(180)
@pytest.mark.asyncio
@pytest.mark.usefixtures("share_package_caches")
@pytest.mark.cpu_limit(
    2.0, reason="配布物を共有する3台の実MCPで元版の更新・削除・回収を確認する最小構成。Linux CI実測CPU0.54秒"
)
async def test_stable_plugin_root_shared_across_processes(
    tmp_path: pathlib.Path,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    plugin = pathlib.Path(__file__).resolve().parents[2]
    manifest = json.loads((plugin / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    version = manifest["version"]
    source = tmp_path / "distribution" / version
    _copy_plugin_distribution(plugin, source)
    version_file = pathlib.Path("skills/atk-mode/SKILL.md")
    original = (source / version_file).read_bytes()
    environment = _real_mcp_environment(tmp_path, tmp_path_factory)
    # pyfltr: allow-comment 試験が失敗・中断しても、実MCPが起動した管理サービスを別プロセスで回収する。
    with service_lifetime.guard(tmp_path / "runtime-state"):
        state_base = tmp_path / "runtime-state"
        uv = shutil.which("uv", path=environment["PATH"])
        assert uv is not None
        prepare_plugin_environment(source, environment, timeout=_REAL_MCP_PREPARE_TIMEOUT)
        dependency_environment = plugin_environment.project_environment(source, environment)
        lease_directory = state_base / "agent-toolkit/plugin-root-leases"
        clients: list[ClientSession] = []
        owned: dict[int, psutil.Process] = {}
        logs: list[pathlib.Path] = []
        observed: list[dict[str, Any]] = []
        area: pathlib.Path | None = None
        try:
            # 配布元と保持先の2環境のcold導入に、実MCP操作の予算を加える。
            with contextlib.ExitStack() as files, anyio.fail_after(135):
                async with contextlib.AsyncExitStack() as stack:
                    for index in range(3):
                        root = source if index < 2 else area / version if area is not None else source
                        assert plugin_environment.project_environment(root, environment) == dependency_environment
                        command = plugin_environment.launch_command(root, pathlib.Path("agent_toolkit/agents_server_mcp.py"))
                        log = tmp_path / f"mcp-{index}.stderr"
                        logs.append(log)
                        error_output = files.enter_context(log.open("w", encoding="utf-8"))
                        streams = await stack.enter_async_context(
                            stdio_client(
                                StdioServerParameters(command=uv, args=command[1:], env=environment), errlog=error_output
                            )
                        )
                        client = await stack.enter_async_context(ClientSession(*streams))
                        initialized = await client.initialize()
                        assert initialized.server_info.name == "agents_server"
                        tools = {tool.name for tool in (await client.list_tools()).tools}
                        assert tools == EXPECTED_TOOL_NAMES
                        if index == 0:
                            # pyfltr: allow-comment initializeと一覧は公開前にも返るため、実サービスの応答を待つ。
                            await client.send_ping()
                        clients.append(client)
                        records = [json.loads(path.read_text(encoding="utf-8")) for path in lease_directory.glob("*.json")]
                        leases = [record for record in records if "pid" in record]
                        retained = [record for record in records if "pid" not in record]
                        assert len(leases) == 2
                        assert retained == [{"path": leases[0]["path"]}]
                        if owned:
                            assert {record["pid"] for record in leases} == set(owned)
                        areas = {pathlib.Path(record["path"]) for record in leases}
                        assert len(areas) == 1
                        area = areas.pop()
                        held = area / version
                        registries = list(state_base.rglob("generations.json"))
                        assert len(registries) == 1
                        registry = json.loads(registries[0].read_text(encoding="utf-8"))
                        current = registry["generations"][registry["current"]]
                        assert pathlib.Path(current["root"]) == held
                        if observed:
                            assert current["process"] == observed[0]["process"]
                        marker = json.loads((area / ".agent-toolkit-plugin-root.json").read_text(encoding="utf-8"))
                        assert marker == {
                            "source": str(source),
                            "version": version,
                            "root_name": version,
                            "digest": service_distribution.content_digest(held),
                        }
                        assert list(area.parent.glob("agents-server-plugin-root-*")) == [area]
                        assert (held / version_file).read_bytes() == original
                        for record in leases:
                            process = psutil.Process(record["pid"])
                            assert process_identity.matches(process, record["created_at"], record.get("start_id"))
                            owned[process.pid] = process
                        observed.append(
                            {
                                "server": index,
                                "process": current["process"],
                                "tools": sorted(tools),
                                "leases": leases,
                                "marker": marker,
                            }
                        )
                        if index == 1:
                            (source / version_file).write_text("更新された配布元", encoding="utf-8")
                            assert (held / version_file).read_bytes() == original
                            for client in clients:
                                assert {tool.name for tool in (await client.list_tools()).tools} == EXPECTED_TOOL_NAMES
                            shutil.rmtree(source)
                            assert not source.exists()
                            for target in (area, held):
                                protected = subprocess.run(
                                    [sys.executable, str(_cleanup_entry(tmp_path)), str(target)],
                                    capture_output=True,
                                    text=True,
                                    encoding="utf-8",
                                    env=environment,
                                    timeout=15,
                                    check=False,
                                )
                                assert protected.returncode == 2, protected.stderr
                    for client in clients:
                        assert {tool.name for tool in (await client.list_tools()).tools} == EXPECTED_TOOL_NAMES
                        listed = await client.call_tool("list", {})
                        assert not listed.is_error
                        assert listed.structured_content is not None and listed.structured_content["sessions"] == []
                    assert area is not None
                    assert (area / version / version_file).read_bytes() == original
        finally:
            _stop_mcp_services(state_base)
            for log in logs:
                print(f"S02 MCP診断 {log.name}:\n" + log.read_text(encoding="utf-8"))
        assert area is not None
        cleaned = subprocess.run(
            [sys.executable, str(_cleanup_entry(tmp_path)), str(area)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=environment,
            timeout=15,
            check=False,
        )
        assert cleaned.returncode == 0, cleaned.stderr
        assert not area.exists()
        print("S02: " + json.dumps({"observed": observed, "terminated_processes": sorted(owned), "root_removed": str(area)}))
