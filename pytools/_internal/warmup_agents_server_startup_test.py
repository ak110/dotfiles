import asyncio
import contextlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time
from typing import Any, cast
from unittest.mock import Mock

import psutil
import pytest
from agent_toolkit._agents_server import service_forward, service_rpc, service_transport
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._agents_server.service_publication_test import (
    _OWNED,
    _PARENT,
    _SESSION,
    _launch_previous_generation,
    _wait_for_child_file,
)
from agent_toolkit._agents_server.service_publication_test_child import PREVIOUS_GENERATION
from agent_toolkit._common import (
    delegated_session,
    plugin_environment,
    process_scan,
    process_tree,
    service_distribution,
    windows_job,
)
from agent_toolkit._common.runtime_environment import CallerContext
from agent_toolkit._testing import git_repository as git
from agent_toolkit._testing import isolation
from agent_toolkit._testing.codex_plugin_support import _REAL_MCP_PREPARE_TIMEOUT
from agent_toolkit._testing.plugin_environment_support import prepare_plugin_environment
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.types import CallToolResult

from pytools import post_apply
from pytools._internal import common as _common
from pytools._internal import warmup_agents_server as _warmup
from pytools._internal.warmup_agents_server import _check_startup as _CHECK_STARTUP

_PLUGIN_ROOT = pathlib.Path(plugin_environment.__file__).resolve().parents[2]


@pytest.fixture(name="prepared_service_environment", scope="module")
def _prepared_service_environment(tmp_path_factory: pytest.TempPathFactory) -> dict[str, str]:
    # WindowsのDLL読み込みが260文字のパス上限を超えないよう、短い領域へ準備する。  # pyfltr: allow-comment
    runtime = tmp_path_factory.mktemp("rt")
    uv_cache = isolation.host_package_cache_environ()["UV_CACHE_DIR"]
    with isolation.isolated_development_state(runtime):
        environment = dict(os.environ, AGENT_TOOLKIT_RUNTIME_DATA=str(runtime), UV_CACHE_DIR=uv_cache)
        prepare_plugin_environment(_PLUGIN_ROOT, environment, timeout=_REAL_MCP_PREPARE_TIMEOUT)
    keys = ("AGENT_TOOLKIT_RUNTIME_DATA", "PATH", "UV_CACHE_DIR", "UV_PYTHON", "UV_PYTHON_DOWNLOADS")
    return {key: environment[key] for key in keys}


@pytest.fixture(name="service_environment")
def _service_environment(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, prepared_service_environment: dict[str, str]
) -> dict[str, str]:
    # HOMEやWindowsのKnownFolderの隔離は、テストごとの自動fixtureの値を保つ。  # pyfltr: allow-comment
    for key, value in prepared_service_environment.items():
        monkeypatch.setenv(key, value)
    root = tmp_path.resolve()
    config = _warmup.config_settings.config_file_path().resolve()
    namespace = service_transport.namespace(CallerContext(os.environ, tmp_path)).resolve()
    assert config.is_relative_to(root), config
    assert namespace.is_relative_to(root), namespace
    return dict(os.environ)


def _registered_service_running(service: psutil.Process, identity: str) -> bool:
    try:
        if service_transport.process_identity(service.pid) != identity:
            return False
        status = service.status()
        # リーダーだけが終了していても、他のスレッドが動いている間は停止が必要。  # pyfltr: allow-comment
        return status != psutil.STATUS_DEAD and (status != psutil.STATUS_ZOMBIE or service.num_threads() != 1)
    except FileNotFoundError, ProcessLookupError, psutil.NoSuchProcess:
        return False


def _stop_services(directory: pathlib.Path) -> None:
    for path in directory.glob("*.json"):
        if not re.fullmatch(r"[0-9a-f]{64}", path.stem):
            continue
        identity = json.loads(path.read_text(encoding="utf-8"))["process"]
        with contextlib.suppress(psutil.NoSuchProcess):
            service = psutil.Process(int(identity.split(":", 1)[0]))
            if not _registered_service_running(service, identity):
                continue
            owners = [process for process in service.parents() if _serves(process, directory)]
            result = process_tree.stop_tree(owners[-1] if owners else service)
            assert not result.residual and not result.unresolved, result.descriptions()
            if _registered_service_running(service, identity):
                service.kill()
                deadline = time.monotonic() + process_tree.RECLAIM_TIMEOUT_SECONDS
                while _registered_service_running(service, identity):
                    assert time.monotonic() < deadline, process_scan.identity(service.pid)
                    time.sleep(0.02)


@pytest.mark.parametrize(("stage", "error"), [("identity", PermissionError), ("status", psutil.AccessDenied)])
def test_stop_services_does_not_accept_unreadable_process(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, stage: str, error: type[Exception]
) -> None:
    record = tmp_path / f"{'a' * 64}.json"
    record.write_text(json.dumps({"process": "123:456"}), encoding="utf-8")
    service = Mock(pid=123)
    if stage == "status":
        service.status.side_effect = error
    monkeypatch.setattr(psutil, "Process", lambda _pid: service)
    monkeypatch.setattr(
        service_transport, "process_identity", Mock(return_value="123:456", side_effect=error if stage == "identity" else None)
    )
    with pytest.raises(error):
        _stop_services(tmp_path)


@pytest.mark.parametrize(("threads", "running"), [(1, False), (2, True)])
def test_registered_zombie_is_running_while_other_threads_remain(
    monkeypatch: pytest.MonkeyPatch, threads: int, running: bool
) -> None:
    service = Mock(pid=123)
    service.status.return_value = psutil.STATUS_ZOMBIE
    service.num_threads.return_value = threads
    monkeypatch.setattr(service_transport, "process_identity", lambda _pid: "123:456")
    assert _registered_service_running(service, "123:456") is running


def _serves(process: psutil.Process, directory: pathlib.Path) -> bool:
    with contextlib.suppress(psutil.Error):
        return str(directory) in process.cmdline()
    return False


def _launch_command(root: pathlib.Path) -> list[str]:
    return [
        sys.executable,
        str(_PLUGIN_ROOT / "scripts" / "launch.py"),
        "--project",
        str(root),
        str(root / "agent_toolkit" / "agents_server_mcp.py"),
    ]


async def _show_on_reconnect(root: pathlib.Path, environment: dict[str, str], cwd: pathlib.Path) -> CallToolResult:
    command = _launch_command(root)
    parameters = StdioServerParameters(command=command[0], args=command[1:], env=environment, cwd=cwd)
    async with stdio_client(parameters) as (read, write), ClientSession(read, write) as client:
        await client.initialize()
        return await client.call_tool("show", {"session_id": _SESSION})


async def _process_loop_cli(
    root: pathlib.Path, environment: dict[str, str], cwd: pathlib.Path, *args: str
) -> subprocess.CompletedProcess[str]:
    def run() -> subprocess.CompletedProcess[str]:
        commands = [sys.executable, str(root / "scripts" / "launch.py"), "--project", str(root)]
        return subprocess.run(
            [*commands, "agent_toolkit/atk.py", "agents", *args],
            env=environment,
            cwd=cwd,
            capture_output=True,
            encoding="utf-8",
            timeout=25,
            check=False,
        )

    return await asyncio.to_thread(run)


@pytest.mark.windows
@pytest.mark.asyncio
@pytest.mark.timeout(180)
@pytest.mark.cpu_limit(8.0, reason="隔離した2配布物で公開MCP、管理コマンド、更新の公開と回収を同じ試行で通す。")
async def test_process_loop_tools_cross_real_deferred_publication(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, service_environment: dict[str, str]
) -> None:
    old_source = pathlib.Path(os.environ.get("TEST_AGENTS_PREVIOUS_DISTRIBUTION", str(_PLUGIN_ROOT)))
    environment = service_environment
    monkeypatch.setattr(_warmup, "_STARTUP_TIMEOUT", 45.0)
    old_root = tmp_path / "old" / "agent-toolkit"
    new_root = tmp_path / "new" / "agent-toolkit"
    ignore = shutil.ignore_patterns(".venv", "__pycache__", "node_modules", "*_test.py")
    shutil.copytree(old_source, old_root, ignore=ignore)
    shutil.copytree(_PLUGIN_ROOT, new_root, ignore=ignore)
    for root in (old_root, new_root):
        shutil.copytree(_PLUGIN_ROOT.with_name("agent-basics"), root.with_name("agent-basics"), ignore=ignore)
    with (new_root / "agent_toolkit" / "agents_server_mcp.py").open("a", encoding="utf-8") as script:
        script.write("# updated\n")
    registry = GenerationRegistry(service_transport.namespace(CallerContext(environment, tmp_path)))
    old_generation, old_version = service_forward.code_identity(old_root, registry.directory)
    new_generation, _ = service_forward.code_identity(new_root, registry.directory)
    registry.reserve(old_generation, old_root, old_version)
    previous_identity = service_distribution.identity(old_root)
    service_distribution.publish(registry.directory, previous_identity)
    script = tmp_path / "previous.py"
    script.write_text(PREVIOUS_GENERATION, encoding="utf-8")
    finish = tmp_path / "finish-turn"
    child_environment = dict(environment, PYTHONPATH=str(old_root), TEST_AGENTS_PREVIOUS_GENERATION=old_generation)
    options = [
        str(registry.directory),
        _PARENT,
        _SESSION,
        "IN_PROGRESS",
        str(tmp_path / "inject-failure"),
        str(finish),
        "legacy_observation",
    ]
    caller = dict(
        environment,
        CLAUDE_CODE_SESSION_ID=_PARENT,
        AGENT_TOOLKIT_PROCESS_LOOP_SESSION="1",
        AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID=_PARENT,
        AGENT_TOOLKIT_PROCESS_LOOP_MCP_ROOT=str(old_root),
    )
    state = caller.copy()
    state.pop("CODEX_THREAD_ID", None)
    state.pop(delegated_session.CALLER_PLUGIN_ROOT_ENV, None)
    isolated_state = {**state, service_distribution.SCOPE_ENV: "integration-test"}
    isolated_directory = service_transport.namespace(CallerContext(isolated_state, tmp_path))
    arguments = json.dumps({"session_id": _SESSION, "prompt": "確認中の指示"})

    async def operations(phase: str, generation: str, count: int) -> None:
        shown = await _show_on_reconnect(new_root, state, tmp_path)
        assert not shown.is_error and shown.structured_content and shown.structured_content.get("status") == "running", shown
        result = await _process_loop_cli(new_root, state, tmp_path, "send-message", "--arguments", arguments)
        assert result.returncode == 0 and "steered" in result.stdout, (result.stdout, result.stderr)
        assert (tmp_path / "delivered-steer").read_text(encoding="utf-8").splitlines() == ["steered"] * count
        current = registry.current()
        assert current is not None and current["generation"] == generation
        print(f"{phase}: MCP show, CLI send-message, generation={generation}, deliveries={count}")

    with subprocess.Popen([sys.executable, str(script), *options], cwd=tmp_path, env=child_environment) as previous:
        try:
            async with asyncio.timeout(135):
                await _wait_for_child_file(registry.directory / f"{old_generation}.json", previous)
                await _wait_for_child_file(tmp_path / "turn-held", previous)
                old = service_rpc.discovery(registry.directory, old_generation)
                registry.publish(
                    old_generation, endpoint=old["endpoint"], process=old["process"], server_instance=old["server_instance"]
                )
                print(f"old={old_root} identity={previous_identity}")
                print(f"new={new_root} identity={service_distribution.identity(new_root)}")
                print(f"normal-scope={registry.directory}")
                await operations("before", old_generation, 1)

                with monkeypatch.context() as isolated:
                    isolated.setenv(service_distribution.SCOPE_ENV, "integration-test")
                    rejected = await _CHECK_STARTUP(_launch_command(new_root))
                assert not rejected.ok and "隔離した管理サービスの起動から通常側へ公開できません" in rejected.message
                current = registry.current()
                assert current is not None and current["generation"] == old_generation
                print(f"isolated: {rejected.message}")
                isolated_show = await _show_on_reconnect(new_root, isolated_state, tmp_path)
                assert isolated_show.is_error or (isolated_show.structured_content or {}).get("status") != "running"
                isolated_cli = await _process_loop_cli(
                    new_root, isolated_state, tmp_path, "send-message", "--arguments", arguments
                )
                assert isolated_cli.returncode != 0 and "steered" not in isolated_cli.stdout
                assert (tmp_path / "delivered-steer").read_text(encoding="utf-8").splitlines() == ["steered"]
                print(f"isolated-scope={isolated_directory}: MCPでは照会できず、CLIは終了{isolated_cli.returncode}で未配送")

                deferred = await _CHECK_STARTUP(_launch_command(new_root))
                assert not deferred.ok and "段階=publish" in deferred.message and "旧世代が受付" in deferred.message, deferred
                print(f"warmup: {deferred.message}")
                assert await service_rpc.request(old, "owns", _OWNED)
                await operations("deferred", old_generation, 2)

                (tmp_path / "finish-hold").touch()
                accepted = await _CHECK_STARTUP(_launch_command(new_root))
                assert accepted.ok, accepted.message
                print(f"warmup: {accepted.message}")
                new = registry.current()
                assert new is not None and new["generation"] == new_generation
                assert service_transport.process_alive(old["process"])
                assert await service_rpc.request(old, "owns", _OWNED)
                assert not await service_rpc.request(new, "owns", _OWNED)
                await operations("published", new_generation, 3)

                finish.touch()
                assert await asyncio.to_thread(previous.wait, 25) == 0
                assert await service_rpc.request(new, "owns", _OWNED)
                result = await _process_loop_cli(new_root, state, tmp_path, "wait")
                assert result.returncode == 0 and "旧世代の作業結果" in result.stdout, (result.stdout, result.stderr)
                print("handover: 旧担当のみから新担当のみへ移譲し、CLI waitで旧成果を受領")
        finally:
            if previous.poll() is None:
                previous.kill()
                await asyncio.to_thread(previous.wait, 10)
            _stop_services(registry.directory)
            _stop_services(isolated_directory)


@pytest.mark.windows
@pytest.mark.timeout(240)
@pytest.mark.cpu_limit(
    4.0,
    reason=(
        "新旧2世代の実配布物で依存確認、MCP初期化、受付切替と停止を確認する。"
        "配布物の比較と回収を含むLinuxの全量検証で所有CPU 3.37秒を観測したため、4秒で上限を設ける。"
    ),
)
@pytest.mark.parametrize(
    "defer",
    [
        False,
        pytest.param(
            True,
            marks=pytest.mark.cpu_limit(6.0, reason="旧受付での公開延期後に、同じ候補で依存・起動と公開確認を再試行する。"),
        ),
    ],
)
@pytest.mark.parametrize("overtaken", [False, True])
def test_published_service_outlives_startup_check(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, service_environment: dict[str, str], defer: bool, overtaken: bool
) -> None:
    """公開した世代は確認用の接続と子の終了後も生存し、次の版が受付を引き継ぐ。  pyfltr: allow-comment

    WindowsのMCP SDKは確認用の子プロセスを離脱不可のKILL_ON_JOB_CLOSEのJobへ入れ、接続を閉じるとJobの全プロセスを止める。
    2026-11-18、確認用の転送側が起動した新世代が確認の終了とともに終了し、受付先が終了した世代を指し続けた。
    """
    environment = service_environment
    monkeypatch.setattr(_warmup, "_STARTUP_TIMEOUT", 120.0)

    previous_root = tmp_path / "previous" / "agent-toolkit"
    updated = tmp_path / "updated" / "agent-toolkit"
    ignore = shutil.ignore_patterns(".venv", "__pycache__", "node_modules", "*_test.py")
    shutil.copytree(_PLUGIN_ROOT, previous_root, ignore=ignore)
    shutil.copytree(previous_root, updated, ignore=ignore)
    if not overtaken:
        with (updated / "agent_toolkit" / "agents_server_mcp.py").open("a", encoding="utf-8") as script:
            script.write("# updated\n")
    repo_id = "github.com/ak110/dotfiles"
    config = _warmup.config_settings.config_file_path()
    config.parent.mkdir(parents=True, exist_ok=True)
    config_text = json.dumps({"repositories": json.dumps({repo_id: {"path": str(updated.parent)}})})
    config.write_text(config_text, encoding="utf-8")
    notes = pathlib.Path(environment["AGENT_TOOLKIT_PRIVATE_NOTES"])
    notes.mkdir()
    shared = notes / _warmup.config_settings.SHARED_SETTINGS_FILENAME
    shared_text = json.dumps({"repositories": json.dumps({repo_id: {"edit": "allow"}})})
    shared.write_text(shared_text, encoding="utf-8")
    monkeypatch.setenv(
        _warmup.config_settings.config_env_name("repositories"),
        json.dumps({repo_id: {"edit": "allow", "path": str(previous_root.parent)}}),
    )
    monkeypatch.setattr(_common, "find_dotfiles_root", lambda: updated.parent)
    monkeypatch.setattr(_warmup, "_targets", lambda: [updated / "agent_toolkit" / "agents_server_mcp.py"])
    monkeypatch.setattr(_warmup.plugin_warmup, "_find_python", lambda _uv: pathlib.Path(sys.executable))
    monkeypatch.setattr(_warmup.windows_security, "is_elevated_above_user_processes", lambda: False)
    monkeypatch.setattr(_warmup.plugin_warmup, "cleanup_prepared", lambda *_args, **_kwargs: None)
    registry = GenerationRegistry(service_transport.namespace(CallerContext(environment, tmp_path)))
    if overtaken:
        for root, version in ((previous_root, "2.340.0"), (updated, "2.340.0.11109")):
            manifest = root / ".claude-plugin" / "plugin.json"
            data = json.loads(manifest.read_text(encoding="utf-8"))
            data["version"] = version
            manifest.write_text(json.dumps(data), encoding="utf-8")
        pending_generation, pending_version = service_forward.code_identity(updated, registry.directory)
        registry.reserve(pending_generation, updated, pending_version)

    def published(target: pathlib.Path) -> dict:
        outcome = asyncio.run(_CHECK_STARTUP(_launch_command(target)))
        assert outcome.ok, outcome.message
        current = registry.current()
        assert current is not None and current["generation"] == service_forward.code_identity(target, registry.directory)[0]
        assert service_transport.process_alive(current["process"])
        return current

    try:
        previous = published(previous_root)
        if defer:

            def blocked(*_args: Any, **_kwargs: Any) -> None:
                raise service_rpc.HandoverDeferred("旧版の準備が終わらないため、現行の受付先をそのまま使う")

            with monkeypatch.context() as deferred:
                deferred.setattr(service_forward, "publish_service", blocked)
                failed, _ = post_apply.run([("agents_server", _warmup.run)])
            assert not failed[0].ok
            assert "段階=publish" in (failed[0].reason or "") and "現行の受付先" in (failed[0].reason or "")
            assert registry.current() == previous and service_transport.process_alive(previous["process"])
            assert _warmup.service_distribution.isolated_scope(registry.directory, updated) is not None
        results, _ = post_apply.run([("agents_server", _warmup.run)])
        assert results[0].ok, results[0].reason
        current = registry.current()
        assert current is not None and current["generation"] == service_forward.code_identity(updated, registry.directory)[0]
        assert current["generation"] != previous["generation"] and service_transport.process_alive(current["process"])
        assert config.read_text(encoding="utf-8") == config_text and shared.read_text(encoding="utf-8") == shared_text

        deadline = time.monotonic() + 30
        while service_transport.process_alive(previous["process"]):
            assert time.monotonic() < deadline, "旧世代が退出しない"
            time.sleep(0.1)
    finally:
        _stop_services(registry.directory)


@pytest.mark.windows
@pytest.mark.timeout(100)
@pytest.mark.cpu_limit(8.0, reason="旧受付と複数の配布物を使い、MCP初期化・公開・当時の公開OIDとの照合を通す。")
@pytest.mark.asyncio
async def test_real_deferred_update_retries_the_develop_publication_after_master_takes_over(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    service_environment: dict[str, str],
) -> None:
    checkout = git.init_repository(pathlib.Path.home() / "dotfiles")
    marker = checkout / "libexec" / "update_dotfiles.py"
    marker.parent.mkdir()
    marker.touch()
    master_root = checkout / "agent-toolkit"
    develop_root = tmp_path / "develop" / "agent-toolkit"
    codex_root = tmp_path / "codex" / "agent-toolkit"
    ignore = shutil.ignore_patterns(".venv", "__pycache__", "node_modules", "*_test.py")
    shutil.copytree(_PLUGIN_ROOT, master_root, ignore=ignore)
    manifest = master_root / ".claude-plugin" / "plugin.json"
    base = json.loads(manifest.read_text(encoding="utf-8"))
    base["version"] = "2.340.0"
    manifest.write_text(json.dumps(base), encoding="utf-8")
    oid = git.commit_all(checkout, "同一OIDで配布版を比較する基点")
    shutil.copytree(master_root, develop_root, ignore=ignore)
    base["version"] = "2.340.0.1"
    (develop_root / ".claude-plugin" / "plugin.json").write_text(json.dumps(base), encoding="utf-8")
    shutil.copytree(develop_root, codex_root, ignore=ignore)
    (codex_root / "codex-test-distribution.json").write_text("{}", encoding="utf-8")
    assert service_distribution.identity(develop_root)[1] != service_distribution.identity(codex_root)[1]
    registry = GenerationRegistry(service_transport.namespace(CallerContext(service_environment, tmp_path)))
    processes: list[subprocess.Popen] = []

    async def verify_route(route: str, expected: int) -> str:
        result = await asyncio.to_thread(
            subprocess.run,
            [
                sys.executable,
                "-m",
                "agent_toolkit.atk",
                "serve",
                "versions",
                "--published",
                oid,
                "--published-branch",
                route,
                "--skip-serve",
            ],
            cwd=checkout,
            env=service_environment,
            capture_output=True,
            encoding="utf-8",
            check=False,
            timeout=15,
        )
        assert result.returncode == expected, (result.stdout, result.stderr)
        assert isinstance(result.stdout, str)
        return result.stdout

    try:
        old = await _launch_previous_generation(tmp_path, registry.directory, "COMPLETED", processes, mode="hold_turn")
        await _wait_for_child_file(tmp_path / "turn-held", processes[0])
        prior = registry.current()
        failed = await _CHECK_STARTUP(_launch_command(develop_root))
        assert not failed.ok and "段階=publish" in failed.message and "引継ぎ準備が成立しない" in failed.message
        assert registry.current() == prior
        assert service_distribution.isolated_scope(registry.directory, develop_root) is not None
        assert service_transport.process_alive(old["process"])
        (tmp_path / "finish-hold").touch()
        (tmp_path / "finish-turn").touch()
        master = await _CHECK_STARTUP(_launch_command(master_root))
        assert master.ok, master.message
        assert "同じOIDのmaster系統と一致" in await verify_route("develop", 1)
        commands = [_launch_command(develop_root), _launch_command(codex_root)]
        outcomes = await _warmup._check_targets(commands)
        for outcome in outcomes:
            assert isinstance(outcome, tuple) and outcome[1] is not None and outcome[1].ok, outcome
        assert "agents_server: 一致" in await verify_route("develop", 0)
        assert await asyncio.to_thread(processes[0].wait, 20) == 0
        current = registry.current()
        assert current is not None and current["version"] == "2.340.0.1"
        assert _warmup._published_targets(commands)
        for root in (develop_root, codex_root):
            result = await _show_on_reconnect(root, {**service_environment, "CODEX_THREAD_ID": _PARENT}, tmp_path)
            assert not result.is_error and result.structured_content is not None, result
            assert result.structured_content["session_id"] == _SESSION
            assert result.structured_content["queried_server_instance"] == current["server_instance"]
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
            process.wait()
        _stop_services(registry.directory)
        _stop_services(
            service_distribution.scoped_namespace(
                registry.directory, service_distribution.DISTRIBUTION_SCOPE_PREFIX + os.path.normcase(str(codex_root))
            )
        )


@pytest.mark.windows
@pytest.mark.timeout(240)
@pytest.mark.cpu_limit(5.0, reason="登録CLIの実プロセス、依存確認と実管理サービスの公開を隔離環境で通す。")
def test_corrected_checkout_can_publish_shared_service(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, service_environment: dict[str, str], caplog
) -> None:
    repo = "github.com/ak110/dotfiles"
    checkout = git.init_repository(tmp_path / "main", origin=f"https://{repo}.git")
    wrong_checkout = git.init_repository(tmp_path / "old", origin=f"https://{repo}.git")
    plugin = checkout / "agent-toolkit"
    shutil.copytree(_PLUGIN_ROOT, plugin, ignore=shutil.ignore_patterns(".venv", "__pycache__", "node_modules", "*_test.py"))
    notes = pathlib.Path(service_environment["AGENT_TOOLKIT_PRIVATE_NOTES"])
    remote = git.init_bare_repository(tmp_path / "notes.git")
    shared_name = _warmup.config_settings.SHARED_SETTINGS_FILENAME
    shared = json.dumps({"repositories": json.dumps({repo: {"edit": "allow"}})})
    git.init_repository(notes, initial_branch="main", origin=str(remote), files={shared_name: shared}, commit_message="seed")
    git.run_git(notes, "push", "-u", "origin", "main")
    local = _warmup.config_settings.config_file_path()
    local.parent.mkdir(parents=True, exist_ok=True)
    registered = {"path": str(wrong_checkout), "overrides": {"edit": "deny"}}
    local.write_text(json.dumps({"repositories": json.dumps({repo: registered})}), encoding="utf-8")
    monkeypatch.setattr(_common, "find_dotfiles_root", lambda: checkout)
    monkeypatch.setattr(_warmup, "_targets", lambda: [plugin / "agent_toolkit" / "agents_server_mcp.py"])
    monkeypatch.setattr(_warmup, "_STARTUP_TIMEOUT", 120.0)
    monkeypatch.setattr(_warmup.windows_security, "is_elevated_above_user_processes", lambda: False)
    monkeypatch.setattr(_warmup.plugin_warmup, "_find_python", lambda _uv: pathlib.Path(sys.executable))
    monkeypatch.setattr(_warmup.plugin_warmup, "cleanup_prepared", lambda *_args, **_kwargs: None)
    caller = CallerContext(service_environment, checkout)
    registry = GenerationRegistry(service_distribution.normal_namespace(caller))
    assert registry.directory == service_transport.namespace(caller)
    assert registry.directory.resolve().is_relative_to(tmp_path.resolve())
    try:
        before, _ = post_apply.run([("agents_server", _warmup.run)])
        assert before[0].ok and registry.current() is None
        assert "更新元が登録先と一致しません" in caplog.text
        cli = subprocess.run(
            [sys.executable, "-m", "agent_toolkit.atk", "config", "repos", "set", repo, "--path", str(checkout)],
            cwd=checkout,
            env={**service_environment, "PYTHONPATH": str(plugin), "PYTHONIOENCODING": "utf-8"},
            capture_output=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
        assert cli.returncode == 0, cli.stdout + cli.stderr
        value = json.loads(json.loads(local.read_bytes())["repositories"])
        assert value == {repo: {**registered, "path": str(checkout.resolve())}}
        assert (notes / shared_name).read_text(encoding="utf-8") == shared
        assert registry.current() is None

        after, _ = post_apply.run([("agents_server", _warmup.run)])
        assert after[0].ok, after[0].reason
        current = registry.current()
        assert current is not None
        assert current["generation"] == service_forward.code_identity(plugin, registry.directory)[0]
        assert service_distribution.source_root(pathlib.Path(current["root"])) == plugin.resolve()
        metadata = json.loads((plugin / ".claude-plugin" / "plugin.json").read_bytes())
        assert current["version"] == metadata["version"]
        assert service_transport.process_alive(current["process"])
    finally:
        _stop_services(registry.directory)


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="Windows Jobの終了が所属プロセスを止める条件を実APIで確かめる")
@pytest.mark.timeout(240)
@pytest.mark.cpu_limit(1.5, reason="実Windows Job・管理サービスと資源回収を通す。sthenoの所有CPU実測は1.079秒。")
def test_service_outlives_killing_job_of_its_launcher(tmp_path: pathlib.Path, service_environment: dict[str, str]) -> None:
    """離脱を許すKILL_ON_JOB_CLOSEのJobの中から起動した管理サービスは、そのJobの終了後も生存する。  pyfltr: allow-comment

    SSHのセッションは所属プロセスをこの種類のJobへ入れ、venvのpython.exeは子を自動で離脱させるJobをその内側に作る。
    2026-11-19、SSHのセッションから起動した管理サービスが外側のJobに残り、セッションの終了とともに終了した。
    """
    environment = service_environment
    caller = service_transport.plugin_caller(CallerContext(environment, tmp_path), _PLUGIN_ROOT)
    registry = GenerationRegistry(service_transport.namespace(caller))
    try:
        with windows_job.WindowsJob() as job:

            def member(command: list[str]) -> subprocess.Popen[bytes]:
                process = subprocess.Popen(  # pylint: disable=consider-using-with
                    command, stdin=subprocess.DEVNULL, env=environment, creationflags=windows_job.CREATE_SUSPENDED
                )
                # _handleはWindows版CPythonの属性であり、Linux上の型検査からは解決できない。  # pyfltr: allow-comment
                job.assign_suspended(int(cast(Any, process)._handle), process.pid)  # pylint: disable=protected-access,no-member
                return process

            launcher = member(_launch_command(_PLUGIN_ROOT))
            unbroken = member([sys.executable, "-c", "import time; time.sleep(600)"])
            assert launcher.wait(timeout=120) == 0
            current = registry.current()
            assert current is not None and service_transport.process_alive(current["process"])

            service = psutil.Process(int(current["process"].split(":", 1)[0]))
            owners = [process for process in service.parents() if _serves(process, registry.directory)]
            assert owners

        unbroken.wait(timeout=30)
        exited, _running = psutil.wait_procs([service, *owners], timeout=3)
        assert not exited
        assert service_transport.process_alive(current["process"])
    finally:
        _stop_services(registry.directory)


@pytest.mark.windows
@pytest.mark.timeout(240)
@pytest.mark.cpu_limit(8.0, reason="4配布物の実管理サービスを起動し、隔離領域の3件を同時に確認する。")
def test_isolated_distributions_are_checked_together_without_stopping_each_other(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, service_environment: dict[str, str]
) -> None:
    """隔離領域の確認を同時に進めても、先に終わった確認が他の管理サービスを止めない。  pyfltr: allow-comment

    2026-11-18、WindowsのMCP SDKのJobに入った管理サービスが、並列に進めた別の確認の終了とともに止まった。
    現在は配布先ごとの隔離領域で、確認用の接続より先にJobの外で管理サービスを起動する。
    """
    monkeypatch.setattr(_warmup, "_STARTUP_TIMEOUT", 120.0)
    ignore = shutil.ignore_patterns(".venv", "__pycache__", "node_modules", "*_test.py")
    roots = []
    for name, version in (("claude", "2.340.1"), ("codex", "2.340.1"), ("agy", "2.340.0"), ("checkout", "2.340.0")):
        root = tmp_path / name / "agent-toolkit"
        shutil.copytree(_PLUGIN_ROOT, root, ignore=ignore)
        shutil.copytree(_PLUGIN_ROOT.with_name("agent-basics"), root.with_name("agent-basics"), ignore=ignore)
        manifest = root / ".claude-plugin" / "plugin.json"
        data = json.loads(manifest.read_text(encoding="utf-8"))
        data["version"] = version
        manifest.write_text(json.dumps(data), encoding="utf-8")
        roots.append(root)
    directory = service_transport.namespace(CallerContext(service_environment, tmp_path))
    scopes = [
        service_distribution.scoped_namespace(
            directory, service_distribution.DISTRIBUTION_SCOPE_PREFIX + os.path.normcase(str(root))
        )
        for root in roots[1:]
    ]
    try:
        outcomes = asyncio.run(_warmup._check_targets([_launch_command(root) for root in roots]))
        for outcome in outcomes:
            assert isinstance(outcome, tuple) and outcome[1] is not None and outcome[1].ok, outcome
        current = GenerationRegistry(directory).current()
        assert current is not None and service_transport.process_alive(current["process"])
        assert service_distribution.source_root(pathlib.Path(current["root"])) == roots[0].resolve()
    finally:
        for namespace in (directory, *scopes):
            _stop_services(namespace)
