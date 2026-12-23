import asyncio
import collections.abc
import contextlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import time
from typing import Any, cast

import psutil
import pytest
from agent_toolkit._agents_server import service_forward, service_rpc, service_transport, service_types
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._agents_server.service_publication_test import (
    _OWNED,
    _PARENT,
    _SESSION,
    _launch_previous_generation,
    _wait_for_child_file,
)
from agent_toolkit._common import (
    plugin_environment,
    service_distribution,
    service_processes,
    windows_job,
)
from agent_toolkit._common.runtime_environment import CallerContext
from agent_toolkit._testing import git_repository as git
from agent_toolkit._testing import isolation, service_lifetime, subprocess_diagnostics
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


def _state_base() -> pathlib.Path:
    return pathlib.Path(os.environ["LOCALAPPDATA" if os.name == "nt" else "XDG_STATE_HOME"])


@pytest.fixture(name="service_environment")
def _service_environment(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, prepared_service_environment: dict[str, str]
) -> collections.abc.Iterator[dict[str, str]]:
    """試験が起動した管理サービスを、試験の成否や中断によらず別プロセスの`guard`で回収する。  pyfltr: allow-comment

    2026-12-07、試験の`finally`の停止処理が例外で抜け、試験用の管理サービスが7日以上残った。
    """
    # HOMEやWindowsのKnownFolderの隔離は、テストごとの自動fixtureの値を保つ。  # pyfltr: allow-comment
    for key, value in prepared_service_environment.items():
        monkeypatch.setenv(key, value)
    root = tmp_path.resolve()
    config = _warmup.config_settings.config_file_path().resolve()
    namespace = service_transport.namespace(CallerContext(os.environ, tmp_path)).resolve()
    assert config.is_relative_to(root), config
    assert namespace.is_relative_to(root), namespace
    assert namespace.parent == _state_base().resolve() / "agent-toolkit" / "services", namespace
    with service_lifetime.guard(_state_base()):
        yield dict(os.environ)


@pytest.mark.real_host
@pytest.mark.timeout(120)
@pytest.mark.cpu_limit(2.0, reason="実配布物から実管理サービスを1つ起動し、別プロセスの回収役で止める。")
def test_guard_recovers_service_when_test_body_fails(tmp_path: pathlib.Path, service_environment: dict[str, str]) -> None:
    """試験本体が途中で例外を起こしても、`guard`を抜けた後に試験用の管理サービスと転送側が残らない。  pyfltr: allow-comment

    2026-12-07、試験の`finally`の停止処理が例外で抜け、試験用の管理サービスが7日以上残った。
    """
    state_base = _state_base().resolve()
    started: list[str] = []
    with pytest.raises(RuntimeError, match="試験本体の失敗"), service_lifetime.guard(state_base):
        started.append(service_forward.ensure_service(CallerContext(service_environment, tmp_path), _PLUGIN_ROOT)["process"])
        assert service_transport.process_alive(started[0])
        assert service_processes.targets(state_base)
        raise RuntimeError("試験本体の失敗")
    assert not service_processes.targets(state_base)
    assert not service_transport.process_alive(started[0])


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


def _normal_start_after_cold_warmup(registry: GenerationRegistry, root: pathlib.Path, environment: dict[str, str]) -> None:
    if sys.platform != "linux":
        return
    assert registry.current() is None
    assert not registry.generations() or all(not item.get("ready") for item in registry.generations().values())
    assert service_distribution.isolated_scope(registry.directory, root) is None
    caller = CallerContext(environment, root.parent)
    service_forward.ensure_service(caller, root)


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
        return subprocess_diagnostics.run_with_timeout_diagnostics(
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
    # 更新の子だけへ向けた値で、サービスを経て全ての担当へ残してはならない。  pyfltr: allow-comment
    update_only = {
        "CHEZMOI_WORKING_TREE": str(tmp_path),
        "DOTFILES_PRUNE_OUTSIDE_UV": "1",
        "MISE_AUTO_INSTALL": "0",
        "UPDATE_DOTFILES_PUBLISHED_HEAD": "0" * 40,
        "UPDATE_DOTFILES_RUN_ID": "1-1",
    }
    for name, value in {**update_only, "UPDATE_DOTFILES_GIT_TIMEOUT_SEC": "1200"}.items():
        monkeypatch.setenv(name, value)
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

    def published(target: pathlib.Path) -> service_types.PublishedGeneration:
        outcome = asyncio.run(_CHECK_STARTUP(_launch_command(target)))
        assert outcome.ok, outcome.message
        if outcome.shared_deferred:
            _normal_start_after_cold_warmup(registry, target, environment)
        current = registry.current()
        assert current is not None and current["generation"] == service_forward.code_identity(target, registry.directory)[0]
        assert service_transport.process_alive(current["process"])
        return current

    previous = published(previous_root)
    if defer:

        def blocked(*_args: Any, **_kwargs: Any) -> None:
            raise service_rpc.HandoverDeferred(
                "旧版の準備が終わらないため、現行の受付先をそのまま使う",
                abort_acknowledged_for=(previous["generation"], previous["process"]),
            )

        cache = _warmup.post_apply_cache.record_path("agents-server-startup")
        assert not cache.exists()
        with monkeypatch.context() as deferred:
            deferred.setattr(service_forward, "publish_service", blocked)
            results, recommendations = post_apply.run([("agents_server", _warmup.run)])
        with pytest.raises(SystemExit) as exited:
            post_apply.main(runner=lambda: (results, recommendations))
        assert exited.value.code == 0, results[0].reason
        assert results[0].deferred and not cache.exists()
        (notice,) = (entry for entry in results[0].notices if not entry.warning)
        assert "次の接続" in notice.message and "操作は不要" in notice.message
        assert registry.current() == previous and service_transport.process_alive(previous["process"])
        assert _warmup.service_distribution.isolated_scope(registry.directory, updated) is not None
    results, _ = post_apply.run([("agents_server", _warmup.run)])
    assert results[0].ok, results[0].reason
    current = registry.current()
    assert current is not None and current["generation"] == service_forward.code_identity(updated, registry.directory)[0]
    assert current["generation"] != previous["generation"] and service_transport.process_alive(current["process"])
    inherited = psutil.Process(int(current["process"].partition(":")[0])).environ()
    assert not update_only.keys() & inherited.keys()
    assert inherited["UPDATE_DOTFILES_GIT_TIMEOUT_SEC"] == "1200"
    assert config.read_text(encoding="utf-8") == config_text and shared.read_text(encoding="utf-8") == shared_text

    deadline = time.monotonic() + 30
    while service_transport.process_alive(previous["process"]):
        assert time.monotonic() < deadline, "旧世代が退出しない"
        time.sleep(0.1)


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
    assert checkout.is_relative_to(tmp_path)
    git.run_git(checkout, "config", "--local", "core.longpaths", "true")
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
            subprocess_diagnostics.run_with_timeout_diagnostics,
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
        deferred = await _CHECK_STARTUP(_launch_command(develop_root))
        assert deferred.ok and deferred.handover_deferred, deferred.message
        assert registry.current() == prior
        assert service_distribution.isolated_scope(registry.directory, develop_root) is not None
        assert service_transport.process_alive(old["process"])
        await _wait_for_child_file(tmp_path / "later-admitted", processes[0])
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


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="Windowsの通常受付と更新後処理を実際に通す")
@pytest.mark.timeout(100)
@pytest.mark.cpu_limit(12.0, reason="新旧の管理サービス・更新の再試行・MCP再接続を通す（Windowsで所有CPU 8.86秒）。")
def test_post_apply_completes_real_handover_deferral_and_reconnects(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    service_environment: dict[str, str],
) -> None:
    checkout = tmp_path / "installed"
    updated = checkout / "agent-toolkit"
    shutil.copytree(_PLUGIN_ROOT, updated, ignore=shutil.ignore_patterns(".venv", "__pycache__", "node_modules", "*_test.py"))
    prepare_plugin_environment(updated, dict(service_environment), timeout=_REAL_MCP_PREPARE_TIMEOUT)
    assert checkout.is_relative_to(tmp_path)
    monkeypatch.setattr(_common, "find_dotfiles_root", lambda: checkout)
    monkeypatch.setattr(_warmup, "_registered_checkout", lambda: checkout)
    monkeypatch.setattr(_warmup, "_targets", lambda: [updated / "agent_toolkit" / "agents_server_mcp.py"])
    monkeypatch.setattr(_warmup.plugin_warmup, "_find_python", lambda _uv: pathlib.Path(sys.executable))
    monkeypatch.setattr(_warmup.windows_security, "is_elevated_above_user_processes", lambda: False)
    monkeypatch.setattr(_warmup.plugin_warmup, "cleanup_prepared", lambda *_args, **_kwargs: None)
    registry = GenerationRegistry(service_transport.namespace(CallerContext(service_environment, tmp_path)))
    generation, _ = service_forward.code_identity(updated, registry.directory)
    cache = _warmup.post_apply_cache.record_path("agents-server-startup")
    assert cache.resolve().is_relative_to(tmp_path)

    def apply() -> post_apply._StepResult:
        observed: list[post_apply._StepResult] = []

        def runner():
            results, recommendations = post_apply.run([("agents_server", _warmup.run)])
            observed.extend(results)
            return results, recommendations

        with pytest.raises(SystemExit) as exited:
            post_apply.main(runner=runner)
        (result,) = observed
        assert exited.value.code == 0, result.reason
        return result

    processes: list[subprocess.Popen] = []
    try:
        old = asyncio.run(_launch_previous_generation(tmp_path, registry.directory, "COMPLETED", processes, mode="hold_turn"))
        asyncio.run(_wait_for_child_file(tmp_path / "turn-held", processes[0]))
        prior = registry.current()
        assert prior is not None and prior["process"] == old["process"] and prior["generation"] != generation

        deferred = apply()

        assert deferred.deferred and not cache.exists()
        assert any(not notice.warning and "操作は不要" in notice.message for notice in deferred.notices)
        assert registry.current() == prior
        assert asyncio.run(service_rpc.request(old, "owns", _OWNED))
        next_ready = registry.read_ready(generation)
        assert next_ready is not None and next_ready["process"] != old["process"]

        asyncio.run(_wait_for_child_file(tmp_path / "later-admitted", processes[0]))
        (tmp_path / "finish-hold").touch()
        (tmp_path / "finish-turn").touch()
        retried = apply()
        assert not retried.deferred and cache.is_file()
        current = registry.current()
        assert current is not None and current["generation"] == generation and current["process"] == next_ready["process"]
        assert processes[0].wait(20) == 0
        assert asyncio.run(service_rpc.request(current, "owns", _OWNED))
        client_environment = {**service_environment, "CODEX_THREAD_ID": _PARENT}
        assert not client_environment.get(service_distribution.UPDATE_ENV)
        assert not client_environment.get(service_distribution.SCOPE_ENV)
        reconnected = asyncio.run(_show_on_reconnect(updated, client_environment, tmp_path))
        assert not reconnected.is_error and reconnected.structured_content is not None
        assert reconnected.structured_content["session_id"] == _SESSION
        assert reconnected.structured_content["queried_server_instance"] == current["server_instance"]
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
            process.wait()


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
    before, _ = post_apply.run([("agents_server", _warmup.run)])
    assert before[0].ok and registry.current() is None
    assert "更新元が登録先と一致しません" in caplog.text
    cli = subprocess_diagnostics.run_with_timeout_diagnostics(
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
    # 共有に登録がある対象では、端末側に端末の属性（path）だけを残す。  pyfltr: allow-comment
    assert value == {repo: {"path": str(checkout.resolve())}}
    assert (notes / shared_name).read_text(encoding="utf-8") == shared
    assert registry.current() is None

    after, _ = post_apply.run([("agents_server", _warmup.run)])
    assert after[0].ok, after[0].reason
    _normal_start_after_cold_warmup(registry, plugin, service_environment)
    current = registry.current()
    assert current is not None
    assert current["generation"] == service_forward.code_identity(plugin, registry.directory)[0]
    assert service_distribution.source_root(pathlib.Path(current["root"])) == plugin.resolve()
    metadata = json.loads((plugin / ".claude-plugin" / "plugin.json").read_bytes())
    assert current["version"] == metadata["version"]
    assert service_transport.process_alive(current["process"])


@pytest.mark.windows
@pytest.mark.timeout(240)
@pytest.mark.cpu_limit(4.0, reason="実配布物の依存確認、MCP初期化と通常側の管理サービスの公開を通す。")
@pytest.mark.parametrize("scope_kind", ["distribution", "normal", "explicit"])
def test_update_from_isolated_delegate_prepares_normal_service(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, service_environment: dict[str, str], scope_kind: str
) -> None:
    """未公開の配布物から起動した担当の環境で更新しても、通常側を準備し、担当自身の経路は変えない。  pyfltr: allow-comment

    2026-12-06、常駐スケジューラーの反映担当が`update-dotfiles`を実行し、担当が引き継いだ`distribution:`の隔離で
    ウォームアップが4対象とも失敗した。2026-12-08、process-loopのオーケストレーターが持つ通常の管理領域の値`normal`でも
    同じく失敗した。ユーザーが明示した隔離からは、引き続き通常側へ公開しない。
    """
    repo_id = "github.com/ak110/dotfiles"
    plugin = tmp_path / "dotfiles" / "agent-toolkit"
    shutil.copytree(_PLUGIN_ROOT, plugin, ignore=shutil.ignore_patterns(".venv", "__pycache__", "node_modules", "*_test.py"))
    config = _warmup.config_settings.config_file_path()
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(json.dumps({"repositories": json.dumps({repo_id: {"path": str(plugin.parent)}})}), encoding="utf-8")
    notes = pathlib.Path(service_environment["AGENT_TOOLKIT_PRIVATE_NOTES"])
    notes.mkdir()
    shared = json.dumps({"repositories": json.dumps({repo_id: {"edit": "allow"}})})
    (notes / _warmup.config_settings.SHARED_SETTINGS_FILENAME).write_text(shared, encoding="utf-8")
    monkeypatch.setattr(_common, "find_dotfiles_root", lambda: plugin.parent)
    monkeypatch.setattr(_warmup, "_targets", lambda: [plugin / "agent_toolkit" / "agents_server_mcp.py"])
    monkeypatch.setattr(_warmup, "_STARTUP_TIMEOUT", 120.0)
    monkeypatch.setattr(_warmup.windows_security, "is_elevated_above_user_processes", lambda: False)
    monkeypatch.setattr(_warmup.plugin_warmup, "_find_python", lambda _uv: pathlib.Path(sys.executable))
    monkeypatch.setattr(_warmup.plugin_warmup, "cleanup_prepared", lambda *_args, **_kwargs: None)
    registry = GenerationRegistry(service_distribution.normal_namespace(CallerContext(service_environment, tmp_path)))
    # 担当は、転送側が呼出元の配布物から付けた経路を環境に持つ。  # pyfltr: allow-comment
    delegate = service_transport.plugin_caller(CallerContext(service_environment, tmp_path), plugin).environment
    explicit = scope_kind == "explicit"
    scope = {
        "distribution": delegate[service_distribution.SCOPE_ENV],
        "normal": service_distribution.NORMAL_SCOPE,
        "explicit": "run-skill-observation",
    }[scope_kind]
    assert scope.startswith(service_distribution.DISTRIBUTION_SCOPE_PREFIX) == (scope_kind == "distribution")
    monkeypatch.setenv(service_distribution.SCOPE_ENV, scope)
    monkeypatch.setenv("AGENT_TOOLKIT_CALLER_PLUGIN_ROOT", str(plugin))
    delegate_namespace = service_transport.namespace(CallerContext(os.environ, tmp_path))
    assert (delegate_namespace == registry.directory) == (scope_kind == "normal")
    results, _ = post_apply.run([("agents_server", _warmup.run)])
    assert service_transport.namespace(CallerContext(os.environ, tmp_path)) == delegate_namespace
    if explicit:
        assert not results[0].ok and "明示した隔離" in (results[0].reason or "")
        assert registry.current() is None
        return
    assert results[0].ok, results[0].reason
    _normal_start_after_cold_warmup(registry, plugin, service_environment)
    current = registry.current()
    assert current is not None and current["generation"] == service_forward.code_identity(plugin, registry.directory)[0]
    assert service_transport.process_alive(current["process"])
    assert service_distribution.isolated_scope(registry.directory, plugin) is None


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
    with windows_job.WindowsJob() as job:

        def member(command: list[str]) -> subprocess.Popen[bytes]:
            process = subprocess.Popen(
                command, stdin=subprocess.DEVNULL, env=environment, creationflags=windows_job.CREATE_SUSPENDED
            )
            # _handleはWindows版CPythonの属性であり、Linux上の型検査からは解決できない。  # pyfltr: allow-comment
            job.assign_suspended(int(cast(Any, process)._handle), process.pid)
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
    outcomes = asyncio.run(_warmup._check_targets([_launch_command(root) for root in roots]))
    for outcome in outcomes:
        assert isinstance(outcome, tuple) and outcome[1] is not None and outcome[1].ok, outcome
    registry = GenerationRegistry(directory)
    _normal_start_after_cold_warmup(registry, roots[0], service_environment)
    current = registry.current()
    assert current is not None and service_transport.process_alive(current["process"])
    assert service_distribution.source_root(pathlib.Path(current["root"])) == roots[0].resolve()
