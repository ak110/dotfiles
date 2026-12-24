from __future__ import annotations

import asyncio
import contextlib
import json
import os
import pathlib
import sys
from collections.abc import AsyncGenerator
from typing import Any

import psutil
import pytest

from agent_toolkit._agents_server import service_transport
from agent_toolkit._common import plugin_environment, process_identity, process_tree
from agent_toolkit._testing.isolation import CONFIG_DIRECTORY_ENVIRONMENT_NAMES, HOME_ENVIRONMENT_NAMES

_CLEANUP_ENTRY_SOURCE = """\"\"\"内部の回収APIへ1件の対象を渡し、拒否を終了コード2で返す試験用スクリプト。\"\"\"
import sys

from agent_toolkit._atk import managed_temp

try:
    managed_temp.cleanup_managed_temp(sys.argv[1])
except managed_temp.ManagedTempError as error:
    print(error, file=sys.stderr)
    sys.exit(2)
"""


def _cleanup_entry(directory: pathlib.Path) -> pathlib.Path:
    entry = directory / "cleanup_entry.py"
    entry.write_text(_CLEANUP_ENTRY_SOURCE, encoding="utf-8")
    return entry


@contextlib.asynccontextmanager
async def _owned_async_child(*args: Any, **kwargs: Any) -> AsyncGenerator[asyncio.subprocess.Process]:
    process = await asyncio.create_subprocess_exec(*args, **kwargs)
    try:
        yield process
    finally:
        try:
            if process.stdin is not None:
                process.stdin.close()
            await process.communicate()
        except BaseException:
            if process.returncode is None:
                process.kill()
            await process.communicate()
            raise


def _make_plugin_root(base: pathlib.Path, version: str, *, versioned: bool, root_is_version: bool = False) -> pathlib.Path:
    root = base / version / "agent-toolkit" if versioned else base / "checkout" / "agent-toolkit"
    if root_is_version:
        root = base / version
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text(f'{{"version": "{version}"}}\n', encoding="utf-8")
    (root / "agent_toolkit").mkdir()
    (root / "agent_toolkit" / "agents_server_mcp.py").write_text("# entry\n", encoding="utf-8")
    (root / "scripts").mkdir()
    for name in ("launch.py", "atk", "atk.cmd", "atk.ps1"):
        (root / "scripts" / name).write_text("# entry\n", encoding="utf-8")
    (root / ".venv").mkdir()
    (root / ".venv" / "pyvenv.cfg").write_text("home = /usr\n", encoding="utf-8")
    return root


def _lease_plugin_source(base: pathlib.Path, version: str = "1.0.0") -> pathlib.Path:
    root = _make_plugin_root(base, version, versioned=True, root_is_version=True)
    (root / "payload.txt").write_text("起動した版", encoding="utf-8")
    return root


_REAL_MCP_PREPARE_TIMEOUT = 120


def _real_mcp_environment(
    tmp_path: pathlib.Path,
    tmp_path_factory: pytest.TempPathFactory,
) -> dict[str, str]:
    environment = dict(os.environ)
    for name in HOME_ENVIRONMENT_NAMES:
        environment[name] = str(tmp_path / "home")
    for name in CONFIG_DIRECTORY_ENVIRONMENT_NAMES:
        environment[name] = str(tmp_path / name.lower())
    state_base = tmp_path / "runtime-state"
    environment.update(XDG_STATE_HOME=str(state_base), LOCALAPPDATA=str(state_base))
    # hash配下の拡張DLLをWindowsのパス長制限内で読み込めるよう、短いworker直下へ置く。 pyfltr: allow-comment(外部制約)
    environment[plugin_environment.RUNTIME_DATA_ENV] = str(tmp_path_factory.mktemp("mcp"))
    environment["PATH"] = os.pathsep.join(
        directory for directory in os.get_exec_path(environment) if pathlib.Path(directory).name != "shims"
    )
    python_directory = pathlib.Path(sys.base_prefix) / "bin" if os.name == "posix" else pathlib.Path(sys.base_prefix)
    environment["PATH"] = str(python_directory) + os.pathsep + environment["PATH"]

    environment.pop("UV_NO_MANAGED_PYTHON", None)
    environment.update(UV_PYTHON=sys.executable, UV_PYTHON_DOWNLOADS="never", UV_LINK_MODE="copy")
    for name in ("PYTHONPATH", "VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT"):
        environment.pop(name, None)
    return environment


_MCP_EXIT_SECONDS = 30


def _wait_mcp_processes(owned: dict[int, psutil.Process]) -> None:
    try:
        _, alive = psutil.wait_procs(list(owned.values()), timeout=_MCP_EXIT_SECONDS)
    except OSError as error:
        alive = []
        for process in owned.values():
            try:
                if process.is_running() and process.status() not in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD):
                    alive.append(process)
            except psutil.NoSuchProcess:
                continue
        if alive:
            raise
        print(f"MCP終了の再確認: wait_error={error}; 全所有identityの生存なし")
    # is_runningはPIDと生成時刻の組で比べるため、再利用されたPIDを同じプロセスとみなさない。
    # zombieはis_runningが真を返すため、ここでは残存として失敗を保つ。 pyfltr: allow-comment(外部制約)
    remaining = []
    for process in alive:
        try:
            if process.is_running():
                remaining.append(f"pid={process.pid} status={process.status()}")
        except psutil.NoSuchProcess:
            continue
    assert not remaining, (
        f"MCP終了確認: {_MCP_EXIT_SECONDS}秒の待機後も所有identityが生存: {remaining}。"
        "スタックトレースで_wait_mcp_processesの呼び出し元を確認し、"
        "そのテストのClientSessionとstdio_clientの終了処理を調べ、"
        "上記PIDの生成時刻・状態を確認して停止未達の処理を特定する。"
    )


def _stop_mcp_service_generation(state_base: pathlib.Path, path: pathlib.Path) -> None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    leases = [
        json.loads(item.read_text(encoding="utf-8"))
        for item in (state_base / "agent-toolkit/plugin-root-leases").glob("*.json")
    ]
    for generation, entry in data["generations"].items():
        if not entry.get("ready"):
            continue
        identity = entry["process"]
        recorded_pid = int(identity.split(":", 1)[0])
        targets = []

        for lease in leases:
            if "pid" not in lease or not pathlib.Path(entry["root"]).is_relative_to(pathlib.Path(lease["path"])):
                continue
            try:
                member = psutil.Process(lease["pid"])
                if not process_identity.matches(member, lease["created_at"], lease.get("start_id")):
                    continue
                if member.cmdline()[-2:] != [str(path.parent), generation]:
                    continue
                if member.pid == recorded_pid:
                    assert service_transport.process_identity(member.pid) == identity
                targets.append(member)
            except psutil.NoSuchProcess, ProcessLookupError, FileNotFoundError:
                continue
        try:
            registered = psutil.Process(recorded_pid)
            if (
                registered.status() not in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD)
                and service_transport.process_identity(recorded_pid) == identity
            ):
                assert any(member.pid == recorded_pid for member in targets) or registered.status() in (
                    psutil.STATUS_ZOMBIE,
                    psutil.STATUS_DEAD,
                )
        except psutil.NoSuchProcess, ProcessLookupError, FileNotFoundError:
            pass
        for member in targets:
            try:
                if not member.is_running() or member.status() in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD):
                    continue
                result = process_tree.stop_tree(member)
                assert not result.residual and not result.unresolved, result.descriptions()
            except psutil.NoSuchProcess:
                continue


_LEGACY_PLUGIN_ROOT_SOURCE = '''"""旧形式の正常系保持生成を実MCPへ提供する試験fixture。"""
from pathlib import Path
import shutil
from agent_toolkit._atk import managed_temp

STABLE_PLUGIN_ROOT_PREFIX = "agents-server-plugin-root"
STABLE_PLUGIN_ROOT_EXCLUDED = (".venv", "__pycache__", ".git", ".launch-uv-cache")
_stable_plugin_roots = {}

def resolve_stable_plugin_root(plugin_root=None):
    root = Path(__file__).resolve().parents[2] if plugin_root is None else plugin_root
    if root not in _stable_plugin_roots:
        area = managed_temp.create_managed_temp(STABLE_PLUGIN_ROOT_PREFIX)
        destination = Path(area) / root.name
        shutil.copytree(
            root, destination,
            ignore=shutil.ignore_patterns(*STABLE_PLUGIN_ROOT_EXCLUDED), symlinks=True,
        )
        _stable_plugin_roots[root] = destination
    return _stable_plugin_roots[root]

SERVER_PLUGIN_ROOT = resolve_stable_plugin_root()
'''
