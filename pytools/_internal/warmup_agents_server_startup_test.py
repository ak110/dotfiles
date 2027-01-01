import asyncio
import os
import pathlib
import shutil
import sys

import pytest
from agent_toolkit._agents_server import service_transport
from agent_toolkit._common import delegated_session, plugin_environment, service_processes
from agent_toolkit._common.runtime_environment import CallerContext
from agent_toolkit._testing import isolation
from agent_toolkit._testing.codex_plugin_support import _REAL_MCP_PREPARE_TIMEOUT
from agent_toolkit._testing.plugin_environment_support import prepare_plugin_environment

from pytools._internal import warmup_agents_server as _warmup

_PLUGIN_ROOT = pathlib.Path(plugin_environment.__file__).resolve().parents[2]


@pytest.fixture(name="prepared_environment", scope="module")
def _prepared_environment(tmp_path_factory: pytest.TempPathFactory) -> dict[str, str]:
    # WindowsのDLL読み込みが260文字のパス上限を超えないよう、短い領域へ準備する。 pyfltr: allow-comment(外部制約)
    runtime = tmp_path_factory.mktemp("rt")
    uv_cache = isolation.host_package_cache_environ()["UV_CACHE_DIR"]
    with isolation.isolated_development_state(runtime):
        environment = dict(os.environ, AGENT_TOOLKIT_RUNTIME_DATA=str(runtime), UV_CACHE_DIR=uv_cache)
        prepare_plugin_environment(_PLUGIN_ROOT, environment, timeout=_REAL_MCP_PREPARE_TIMEOUT)
    keys = ("AGENT_TOOLKIT_RUNTIME_DATA", "PATH", "UV_CACHE_DIR", "UV_PYTHON", "UV_PYTHON_DOWNLOADS")
    return {key: environment[key] for key in keys}


@pytest.mark.windows
@pytest.mark.real_host
@pytest.mark.timeout(240)
@pytest.mark.cpu_limit(8.0, reason="2つの実配布物で、依存の確認とMCPの初期化・一覧・終了を同時に通す。")
def test_real_distributions_start_together_without_a_resident_service(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, prepared_environment: dict[str, str]
) -> None:
    for key, value in prepared_environment.items():
        monkeypatch.setenv(key, value)
    # 公開担当は、委譲先の印を持つシェルから更新する。 pyfltr: allow-comment(判断の理由)
    monkeypatch.setenv(delegated_session.DELEGATED_SESSION_ENV, "1")
    monkeypatch.setenv(delegated_session.OWNER_SESSION_ENV, "owner")
    monkeypatch.setattr(_warmup, "_STARTUP_TIMEOUT", 120.0)
    namespace = service_transport.namespace(CallerContext(os.environ, tmp_path)).resolve()
    assert namespace.is_relative_to(tmp_path.resolve()), namespace
    commands = []
    for name in ("claude", "codex"):
        root = tmp_path / name / "agent-toolkit"
        shutil.copytree(_PLUGIN_ROOT, root, ignore=shutil.ignore_patterns(".venv", "__pycache__", "node_modules", "*_test.py"))
        launcher = str(_PLUGIN_ROOT / "scripts" / "launch.py")
        script = str(root / "agent_toolkit" / "agents_server_mcp.py")
        commands.append([sys.executable, launcher, "--project", str(root), script])

    outcomes = asyncio.run(_warmup._check_targets(commands))  # noqa: SLF001

    for outcome in outcomes:
        assert isinstance(outcome, tuple) and outcome[1] is not None and outcome[1].ok, outcome
    assert not namespace.exists()
    assert not service_processes.targets(namespace.parent.parent.parent)
