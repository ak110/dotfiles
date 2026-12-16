import asyncio
import contextlib
import json
import os
import pathlib
import subprocess
import sys

import anyio
import pytest
from agent_toolkit._agents_server import service_forward, service_rpc, service_transport
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._common import (
    process_tree,
    service_distribution,
)
from agent_toolkit._testing import late_descendant

from pytools._internal import warmup_agents_server as _warmup
from pytools._internal.warmup_agents_server import _check_startup as _CHECK_STARTUP
from pytools._internal.warmup_agents_server import _check_targets as _CHECK_TARGETS
from pytools._internal.warmup_agents_server import _StartupOutcome as _STARTUP_OUTCOME
from pytools._internal.warmup_agents_server_test_support import _write_script


@pytest.mark.parametrize("behavior", ["ready", "empty", "timeout", "exit"])
def test_public_stdio_startup_checks_protocol_and_closes_owned_process(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, behavior: str, caplog: pytest.LogCaptureFixture
) -> None:
    server = _probe_server(tmp_path, behavior)
    monkeypatch.setattr(_warmup, "_STARTUP_TIMEOUT", 0.5)
    tasks: list[asyncio.Task[None]] = []
    fail_after = anyio.fail_after

    async def arm(scope: anyio.CancelScope) -> None:
        ready = tmp_path / ("startup.ready" if behavior == "timeout" else "process.ready")
        while not ready.exists():
            await asyncio.sleep(0.01)
        scope.deadline = anyio.current_time() + (0.05 if behavior == "timeout" else 0.5)

    @contextlib.contextmanager
    def after_ready(delay, **kwargs):
        # pyfltr: allow-comment プロセスの起動時間を除き、応答待ちだけを短い期限で観測する。
        controlled = delay == 0.5
        with fail_after(30 if controlled else delay, **kwargs) as scope:
            if controlled:
                tasks.append(asyncio.create_task(arm(scope)))
            yield scope

    monkeypatch.setattr(anyio, "fail_after", after_ready)

    async def check():
        try:
            return await _CHECK_STARTUP([sys.executable, str(server)])
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    outcome = asyncio.run(check())
    assert outcome.ok is (behavior == "ready")
    if behavior != "ready":
        assert "MCP起動確認に失敗" in outcome.message
        assert str(server) in outcome.message
    if behavior == "exit":
        assert "startup failed" in outcome.message and "Traceback" not in outcome.message
        assert "startup failed" in caplog.text and "Traceback" in caplog.text


def _probe_server(tmp_path: pathlib.Path, behavior: str, *, stderr: str = "") -> pathlib.Path:
    server = tmp_path / "server.py"
    server.write_text(
        "import json, pathlib, sys, time\n"
        f"pathlib.Path({str(tmp_path / 'process.ready')!r}).touch()\n"
        f"sys.stderr.write({stderr!r})\n"
        f"behavior = {behavior!r}\n"
        "for line in sys.stdin:\n"
        "    message = json.loads(line)\n"
        "    if 'id' not in message: continue\n"
        "    if behavior == 'exit':\n"
        "        print('startup failed', file=sys.stderr); sys.exit(7)\n"
        "    if behavior == 'timeout':\n"
        f"        exec({late_descendant.held_source(tmp_path / 'startup.release')!r})\n"
        "    if message['method'] == 'initialize':\n"
        "        result = {'protocolVersion': '2025-11-25', 'capabilities': {'tools': {}},\n"
        "                  'serverInfo': {'name': 'startup-probe', 'version': '1'}}\n"
        "    else:\n"
        "        result = {'tools': [] if behavior == 'empty' else [{'name': 'ping', 'inputSchema': {'type': 'object'}}]}\n"
        "    print(json.dumps({'jsonrpc': '2.0', 'id': message['id'], 'result': result}), flush=True)\n",
        encoding="utf-8",
    )
    return server


@pytest.mark.skipif(sys.platform == "win32", reason="POSIXのファイルサイズ制限を使う")
def test_service_start_keeps_stderr_when_child_cannot_write_files(tmp_path, caplog):
    service = tmp_path / "agent_toolkit" / "_agents_server" / "service.py"
    service.parent.mkdir(parents=True)
    service.touch()
    script = (
        "import os, resource, sys\n"
        "resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))\n"
        "try: os.write(2, b'missing dependency XYZ\\nstartup failed\\n')\n"
        "finally: sys.exit(17)\n"
    )
    outcome = asyncio.run(_CHECK_STARTUP([sys.executable, "-c", script, "--project", str(tmp_path)]))
    assert not outcome.ok and "exit 17" in outcome.message and "startup failed" in outcome.message
    assert "missing dependency XYZ" in caplog.text


@pytest.mark.windows
@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
@pytest.mark.parametrize("failed", ["service-start", "publish", None])
@pytest.mark.parametrize("inherited_job", [False, True])
def test_startup_reports_only_persistent_job_warning_and_preserves_failed_child_output(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failed: str | None,
    inherited_job: bool,
    newline: str,
) -> None:
    root = tmp_path / "root"
    service = root / "agent_toolkit" / "_agents_server" / "service.py"
    service.parent.mkdir(parents=True)
    service.write_text("", encoding="utf-8")
    probe = _probe_server(tmp_path, "ready", stderr=service_forward.INHERITED_JOB_WARNING + "\n短命な確認の診断\n")
    command = [sys.executable, str(probe), "--project", str(root)]
    deferred: list[str | None] = []
    check_command = _warmup.plugin_warmup.check_command

    async def start_service(started: list[str], *, environment: dict[str, str], timeout: float):
        assert timeout > 0
        stderr = "常駐起動の標準エラー\n"
        if inherited_job:
            stderr += service_forward.INHERITED_JOB_WARNING + "\n"
        deferred.append(environment.get(service_forward.DEFER_PUBLISH_ENV))
        code = 1 if failed == "service-start" else 0
        script = f"import sys; sys.stderr.reconfigure(newline={newline!r}); sys.stderr.write({stderr!r}); sys.exit({code})"
        return await check_command([started[0], "-c", script], environment=environment, timeout=timeout)

    def publish(_caller: object, target: pathlib.Path, *, timeout: float, approved: tuple[str, str]) -> dict:
        assert target == root and timeout > 0
        assert approved == _warmup.service_distribution.identity(root)
        if failed == "publish":
            raise RuntimeError("候補の世代が生存していない")
        return {}

    monkeypatch.setattr(_warmup.plugin_warmup, "check_command", start_service)
    monkeypatch.setattr(service_forward, "update_can_use_shared_acceptance", lambda _registry: True)
    monkeypatch.setattr(service_forward, "publish_service", publish)
    outcome = asyncio.run(_CHECK_STARTUP(command))
    assert outcome.ok is (failed is None)
    assert outcome.inherited_job is (inherited_job and failed != "service-start")
    if failed is not None:
        assert f"段階={failed}" in outcome.message
        assert "常駐起動の標準エラー" in caplog.text and "Traceback" in caplog.text
        assert ("短命な確認の診断" in caplog.text) is (failed == "publish")
    if failed == "service-start":
        assert "子の出力: 常駐起動の標準エラー" in outcome.message
    assert deferred == ["1"]


@pytest.mark.parametrize("compatible", [False, True])
def test_shared_warmup_defers_to_an_isolated_probe_unless_the_peer_is_reachable(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, compatible: bool
) -> None:
    root = tmp_path / "root"
    service = root / "agent_toolkit" / "_agents_server" / "service.py"
    service.parent.mkdir(parents=True)
    service.write_text("", encoding="utf-8")
    scope_env = _warmup.service_distribution.SCOPE_ENV
    monkeypatch.delenv(scope_env, raising=False)
    shared = tmp_path / "shared"
    shared.mkdir()
    monkeypatch.setattr(_warmup.service_distribution, "normal_namespace", lambda _caller: shared)
    command = [sys.executable, str(_probe_server(tmp_path, "ready")), "--project", str(root)]
    original = _warmup.plugin_warmup.check_command
    scopes = []
    published = []

    async def start_service(started: list[str], *, environment: dict[str, str], timeout: float):
        scopes.append(environment.get(scope_env))
        return await original([started[0], "-c", "pass"], environment=environment, timeout=timeout)

    def publish(_caller: object, target: pathlib.Path, **_kwargs: object) -> dict:
        published.append(target)
        return {}

    monkeypatch.setattr(_warmup.plugin_warmup, "check_command", start_service)
    monkeypatch.setattr(service_forward, "update_can_use_shared_acceptance", lambda _registry: compatible)
    monkeypatch.setattr(service_forward, "publish_service", publish)
    outcome = asyncio.run(_CHECK_STARTUP(command))
    assert outcome.ok
    assert outcome.shared_deferred is not compatible
    assert published == ([root] if compatible else [])
    assert scopes == ([None] if compatible else [f"distribution:{os.path.normcase(str(root))}"])
    registry = GenerationRegistry(tmp_path / "shared")
    assert registry.current() is None
    assert (service_distribution.isolated_scope(registry.directory, root) is None) is not compatible


@pytest.mark.parametrize(
    "condition",
    [
        "healthy",
        "missing",
        "unconfirmed",
        "unresponsive",
        "changed-before-ping",
        "changed-after-ping",
        "restored-epoch",
        "wrong-ack",
        "other-error",
    ],
)
def test_publish_deferral_requires_the_same_responsive_acceptance(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    condition: str,
) -> None:
    root = tmp_path / "root"
    _write_script(root / "agent_toolkit" / "_agents_server" / "service.py")
    command = [sys.executable, str(_probe_server(tmp_path, "ready")), "--project", str(root)]
    old = {"generation": "old", "process": "old-process", "endpoint": "fixture", "epoch": 1}
    replacement = {**old, "process": "other-process"}
    current = None if condition == "missing" else old
    probes: list[dict[str, object]] = []
    check_command = _warmup.plugin_warmup.check_command

    async def start_service(started: list[str], *, environment: dict[str, str], timeout: float):
        return await check_command([started[0], "-c", "pass"], environment=environment, timeout=timeout)

    def publish(*_args: object, **_kwargs: object) -> dict:
        nonlocal current
        if condition == "other-error":
            raise RuntimeError("別の公開失敗")
        if condition == "changed-before-ping":
            current = replacement
        if condition == "restored-epoch":
            current = {**old, "epoch": 2}
        identity = {"unconfirmed": None, "wrong-ack": ("other", "other-process")}.get(condition, ("old", "old-process"))
        raise service_rpc.HandoverDeferred("引継ぎを延期", abort_acknowledged_for=identity)

    def ping(target: dict[str, object], deadline: float) -> bool:
        nonlocal current
        assert target == old and deadline > 0
        probes.append(target)
        if condition == "changed-after-ping":
            current = replacement
        return condition != "unresponsive"

    monkeypatch.setattr(_warmup.plugin_warmup, "check_command", start_service)
    monkeypatch.setattr(GenerationRegistry, "current", lambda _registry: current)
    monkeypatch.setattr(service_forward, "update_can_use_shared_acceptance", lambda _registry: True)
    monkeypatch.setattr(service_forward, "publish_service", publish)
    monkeypatch.setattr(_warmup, "_probe_current_acceptance", ping)

    outcome = asyncio.run(_CHECK_STARTUP(command))

    if condition == "healthy":
        assert outcome.ok and outcome.handover_deferred, outcome.message
        assert not outcome.shared_deferred
    else:
        expected = "別の公開失敗" if condition == "other-error" else "引継ぎを延期"
        assert not outcome.ok and "段階=publish" in outcome.message and expected in outcome.message
    should_probe = condition not in {
        "missing",
        "unconfirmed",
        "changed-before-ping",
        "restored-epoch",
        "wrong-ack",
        "other-error",
    }
    assert probes == ([old] if should_probe else [])


@pytest.mark.parametrize("handover_deferred", [False, True])
def test_multiple_distributions_only_publish_the_newest_for_shared_use(tmp_path, monkeypatch, handover_deferred):
    commands = []
    for name, version in (("develop", "2.340.0.11109"), ("old-checkout", "2.328.0"), ("master", "2.340.0")):
        root = tmp_path / name
        service = root / "agent_toolkit" / "_agents_server" / "service.py"
        _write_script(service)
        manifest = root / ".claude-plugin" / "plugin.json"
        manifest.parent.mkdir()
        manifest.write_text(json.dumps({"version": version}), encoding="utf-8")
        commands.append([sys.executable, "--project", str(root), str(service)])
    calls = []

    async def dependency(command):
        return _warmup.plugin_warmup.CommandOutcome(command, subprocess.CompletedProcess(command, 0, "", ""), 0)

    async def startup(command, *, publish_shared=True, permit_alias=False):
        calls.append((pathlib.Path(command[2]).name, publish_shared, permit_alias))
        return _STARTUP_OUTCOME(True, "起動確認済み", handover_deferred=publish_shared and handover_deferred)

    monkeypatch.setattr(_warmup.plugin_warmup, "check_command", dependency)
    monkeypatch.setattr(_warmup, "_check_startup", startup)
    checked = asyncio.run(_warmup._check_targets(commands))
    for outcome in checked:
        assert isinstance(outcome, tuple) and outcome[1] is not None and outcome[1].ok
    allow_alias = not handover_deferred
    assert calls == [("develop", True, False), ("old-checkout", False, allow_alias), ("master", False, allow_alias)]


def test_only_a_verified_distribution_of_the_published_generation_joins_the_shared_receiver(tmp_path, monkeypatch):
    directory = tmp_path / "services"
    registry = GenerationRegistry(directory)
    monkeypatch.setattr(service_distribution, "normal_namespace", lambda _caller: directory)
    roots = []
    for name, source in (("claude", ""), ("codex", ""), ("trial", "other_code = True\n")):
        root = tmp_path / name
        service = _write_script(root / "agent_toolkit" / "_agents_server" / "service.py")
        service.write_text(source, encoding="utf-8")
        manifest = root / ".claude-plugin" / "plugin.json"
        manifest.parent.mkdir()
        manifest.write_text('{"version":"2.340.0.11109"}', encoding="utf-8")
        (root / "config.json").write_text(json.dumps({"distribution": name}), encoding="utf-8")
        roots.append(root)
    canonical, alias, trial = roots
    generation, version = service_forward.code_identity(canonical, directory)
    registry.reserve(generation, canonical, version)
    pid = service_transport.process_identity(os.getpid())
    current = registry.publish(generation, endpoint="shared", process=pid)
    service_distribution.publish(directory, service_distribution.identity(canonical))
    assert service_distribution.isolated_scope(directory, alias) is not None
    _warmup._publish_distribution_alias(alias, service_distribution.identity(alias))
    _warmup._publish_distribution_alias(trial, service_distribution.identity(trial))
    assert service_distribution.isolated_scope(directory, alias) is None
    assert service_distribution.isolated_scope(directory, trial) is not None
    assert registry.current() == current


def test_unreclaimed_startup_process_is_reported_apart_from_startup_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    commands = [["python", "first"], ["python", "second"]]

    async def dependency(command):
        return _warmup.plugin_warmup.CommandOutcome(command, subprocess.CompletedProcess(command, 0, "", ""), 0)

    async def startup(command):
        if command[-1] == "first":
            raise process_tree.ReclaimError(["1: 残存"], [], context="起動確認")
        return _STARTUP_OUTCOME(True, command[-1])

    monkeypatch.setattr(_warmup.plugin_warmup, "check_command", dependency)
    monkeypatch.setattr(_warmup, "_check_startup", startup)
    first, second = asyncio.run(_CHECK_TARGETS(commands))
    assert isinstance(first, process_tree.ReclaimError)
    assert not isinstance(second, BaseException) and second[1] is not None and second[1].ok


@pytest.mark.parametrize("failed", [None, "dependency", "startup", "exception"])
def test_parallel_checks_keep_order_and_collect_other_roots(monkeypatch, failed):
    """依存確認は独立rootを重ね、MCP起動確認は重ねず、1root失敗でも残るrootの確認を終了まで回収する。

    Windowsでは先に終わった起動確認が、共有の管理サービスを他の確認の接続中に止めるため、起動確認を重ねない。
    pyfltr: allow-comment
    """
    commands = [["python", name] for name in ("first", "second", "third")]
    observed = []
    active_startups = [0]
    max_active_startups = [0]

    async def exercise():
        all_started = asyncio.Event()

        async def dependency(command):
            name = command[-2]
            observed.append((name, "dependency"))
            if len(observed) == 3:
                all_started.set()
            await asyncio.wait_for(all_started.wait(), 5)
            if name == "second" and failed == "exception":
                raise RuntimeError("確認の例外")
            code = 7 if name == "second" and failed == "dependency" else 0
            return _warmup.plugin_warmup.CommandOutcome(command, subprocess.CompletedProcess(command, code, "", ""), 0)

        async def startup(command):
            observed.append((command[-1], "startup"))
            active_startups[0] += 1
            max_active_startups[0] = max(max_active_startups[0], active_startups[0])

            await asyncio.sleep(0.01)
            active_startups[0] -= 1
            return _STARTUP_OUTCOME(not (command[-1] == "second" and failed == "startup"), command[-1])

        monkeypatch.setattr(_warmup.plugin_warmup, "check_command", dependency)
        monkeypatch.setattr(_warmup, "_check_startup", startup)
        return await _CHECK_TARGETS(commands)

    outcomes = asyncio.run(exercise())
    assert len(outcomes) == 3
    first, second, third = outcomes
    assert not isinstance(first, BaseException)
    assert not isinstance(third, BaseException)
    assert first[1] is not None and first[1].ok
    assert third[1] is not None and third[1].ok
    assert ("first", "startup") in observed and ("third", "startup") in observed
    assert max_active_startups[0] == 1
    if failed == "exception":
        assert isinstance(second, RuntimeError)
    else:
        assert not isinstance(second, BaseException)
        if failed == "dependency":
            assert second[1] is None
        else:
            assert second[1] is not None
            assert second[1].ok is (failed is None)
