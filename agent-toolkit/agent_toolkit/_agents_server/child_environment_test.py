from __future__ import annotations

import asyncio
import contextlib
import json
import os
import pathlib
import shutil
import sys
from collections.abc import Generator
from typing import Any

import claude_agent_sdk
import pytest

from agent_toolkit._agents_server import (
    child_environment,
    claude,
    cli_turn,
    codex,
    launch_requests,
    launch_requests_preflight,
    mcp_tools,
    plugin_root,
    runner,
)
from agent_toolkit._atk import claude_connection
from agent_toolkit._common import delegated_session, inherited_venv, plugin_environment, runtime_environment
from agent_toolkit._testing import fixed_responses
from agent_toolkit._testing.agents_server_support import AssistantMessage, QueueClaudeClient

_ROOT = pathlib.Path(child_environment.__file__).resolve().parents[2]
_OBSERVED = ("UV_PROJECT_ENVIRONMENT", inherited_venv.PLUGIN_RUNTIME_ENVIRONMENT_KEY, inherited_venv.LAUNCH_RESTORE_KEY)


async def _ignore_message(_value: dict[str, Any]) -> None:
    pass


@contextlib.contextmanager
def _launched(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, *, bound: bool, user: str | None) -> Generator[str]:
    caller = {key: value for key, value in os.environ.items() if key != "UV_PROJECT_ENVIRONMENT"}
    if user is not None:
        caller["UV_PROJECT_ENVIRONMENT"] = user
    launched = plugin_environment.launch_environment(_ROOT, caller)
    if bound:
        with runtime_environment.bind(runtime_environment.CallerContext(launched, tmp_path)):
            yield launched["UV_PROJECT_ENVIRONMENT"]
        return
    for key in _OBSERVED:
        monkeypatch.delenv(key, raising=False)
    for key, value in launched.items():
        monkeypatch.setenv(key, value)
    yield launched["UV_PROJECT_ENVIRONMENT"]


@pytest.mark.parametrize("bound", [True, False], ids=["caller-context", "process-environment"])
@pytest.mark.parametrize("user", [None, "/caller/project-env"], ids=["user-unset", "user-set"])
def test_preflight_child_receives_caller_project_environment(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, bound: bool, user: str | None
) -> None:
    output = tmp_path / "child-env.json"
    command = (
        sys.executable,
        "-c",
        "import json, os, sys; open(sys.argv[1], 'w').write(json.dumps({k: os.environ.get(k) for k in sys.argv[2:]}))",
        str(output),
        *_OBSERVED,
    )
    with _launched(monkeypatch, tmp_path, bound=bound, user=user) as shared:
        assert launch_requests_preflight._run_preflight_command(command, str(tmp_path)) is None

    observed = json.loads(output.read_text(encoding="utf-8"))
    assert observed == {"UV_PROJECT_ENVIRONMENT": user, **dict.fromkeys(_OBSERVED[1:])}
    assert shared not in observed.values()


@pytest.mark.parametrize("bound", [True, False], ids=["caller-context", "process-environment"])
@pytest.mark.parametrize("user", [None, "/caller/project-env"], ids=["user-unset", "user-set"])
@pytest.mark.asyncio
async def test_codex_app_server_receives_caller_project_environment(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, bound: bool, user: str | None
) -> None:
    captured: dict[str, str] = {}

    async def spawn(*_args: Any, **kwargs: Any) -> Any:
        captured.update(kwargs["env"])
        raise OSError("起動境界で停止")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    with _launched(monkeypatch, tmp_path, bound=bound, user=user):
        client = codex.JsonRpcProcess(_ignore_message, _ignore_message)
        with pytest.raises(codex.AppServerError, match="failed to start"):
            await client.start()

    assert {key: captured.get(key) for key in _OBSERVED} == {"UV_PROJECT_ENVIRONMENT": user, **dict.fromkeys(_OBSERVED[1:])}


@pytest.mark.parametrize("bound", [True, False], ids=["caller-context", "process-environment"])
@pytest.mark.parametrize("user", [None, "/caller/project-env"], ids=["user-unset", "user-set"])
def test_cli_turn_child_receives_caller_project_environment(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, bound: bool, user: str | None
) -> None:
    with _launched(monkeypatch, tmp_path, bound=bound, user=user):
        env = cli_turn._child_env(None, "")

    assert {key: env.get(key) for key in _OBSERVED} == {"UV_PROJECT_ENVIRONMENT": user, **dict.fromkeys(_OBSERVED[1:])}


@pytest.mark.parametrize("parent", [None, "claude"])
def test_cli_turn_marks_child_as_agent(monkeypatch: pytest.MonkeyPatch, parent: str | None) -> None:
    if parent is None:
        monkeypatch.delenv("AI_AGENT", raising=False)
    else:
        monkeypatch.setenv("AI_AGENT", parent)
    assert cli_turn._child_env(None, "")["AI_AGENT"] == "1"


@pytest.mark.parametrize("bound", [True, False], ids=["caller-context", "process-environment"])
@pytest.mark.parametrize("user", [None, "/caller/project-env"], ids=["user-unset", "user-set"])
@pytest.mark.asyncio
async def test_claude_sdk_child_receives_caller_project_environment(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, bound: bool, user: str | None
) -> None:
    monkeypatch.setattr(child_environment, "_INHERITED", {})
    monkeypatch.setattr(launch_requests, "_HANDOFF_SESSION", None)
    selected = claude_connection.Connection("inherit")
    fixed_responses.connections(monkeypatch, claude_connection.Candidates((selected,)))
    effective: list[dict[str, str]] = []

    def factory(options: Any) -> QueueClaudeClient:
        text = options.settings if options.settings.startswith("{") else pathlib.Path(options.settings).read_text()
        effective.append({**os.environ, **options.env, **json.loads(text).get("env", {})})
        return QueueClaudeClient(
            [[claude_agent_sdk.SystemMessage("init", {"session_id": "sdk-env"}), AssistantMessage("開始")]]
        )

    with _launched(monkeypatch, tmp_path, bound=bound, user=user):
        if not bound:
            mcp_tools._prepare_child_environment()
        async with claude.ClaudeServerManager(client_factory=factory) as backend:
            await backend.start("調査", str(tmp_path))

    assert {key: effective[0].get(key) for key in _OBSERVED} == {
        "UV_PROJECT_ENVIRONMENT": user,
        **dict.fromkeys(_OBSERVED[1:]),
    }


@pytest.mark.parametrize("retained_behind", [False, True], ids=["retained-absent", "retained-behind"])
def test_cli_turn_child_resolves_the_retained_atk(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, retained_behind: bool
) -> None:
    stale = tmp_path / "claude-plugin-input-x" / "agent-toolkit" / "scripts"
    stale.mkdir(parents=True)
    for name in ("atk", "atk.cmd"):
        (stale / name).write_text("", encoding="utf-8")
        (stale / name).chmod(0o755)
    retained = plugin_root.SERVER_PLUGIN_ROOT
    entries = [str(stale), *([str(retained / "scripts")] if retained_behind else [])]
    monkeypatch.setenv("PATH", os.pathsep.join([*entries, os.environ["PATH"]]))
    monkeypatch.delenv(delegated_session.PLUGIN_ROOT_ENV, raising=False)

    env = cli_turn._child_env(None, "")

    resolved = shutil.which("atk", path=env["PATH"])
    assert resolved is not None
    assert pathlib.Path(resolved).parent == retained / "scripts"
    assert env[delegated_session.PLUGIN_ROOT_ENV] == str(retained)


def _exec_prompt(role: str) -> str:
    return f"役割: レーン実行タスク（exec）\n入力:\n担当種別: {role}\n引き継ぎ記録先: なし\n"


@pytest.mark.parametrize(("role", "expected"), [("CI修正担当", "1"), ("レーン担当", None), ("レビュー修正担当", None)])
def test_cli_turn_child_marks_only_ci_fix_role_for_slot_priority(
    monkeypatch: pytest.MonkeyPatch, role: str, expected: str | None
) -> None:
    monkeypatch.setenv(delegated_session.SLOT_PRIORITY_ENV, "1")
    env = cli_turn._child_env(None, _exec_prompt(role))
    assert env.get(delegated_session.SLOT_PRIORITY_ENV) == expected
    assert delegated_session.SLOT_PRIORITY_ENV not in child_environment.inherited()


def test_slot_priority_requires_exec_role_and_ci_fix_input_line() -> None:
    assert delegated_session.launch_environment(_exec_prompt("CI修正担当")) == {delegated_session.SLOT_PRIORITY_ENV: "1"}
    assert delegated_session.launch_environment("役割: 実行レビュー（exec-review）\n担当種別: CI修正担当\n") == {}
    assert delegated_session.launch_environment("役割: レーン実行タスク（exec）\n- `担当種別: CI修正担当`の時\n") == {}


@pytest.mark.parametrize(("user", "expected"), [(None, "2"), ("8", "8")], ids=["user-unset", "user-set"])
@pytest.mark.parametrize("engine", ["claude", "codex", "agy"])
@pytest.mark.asyncio
async def test_agents_limit_the_threads_of_checks_and_searches(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, engine: str, user: str | None, expected: str
) -> None:
    captured: dict[str, str] = {}

    async def spawn(*_args: Any, **kwargs: Any) -> Any:
        captured.update(kwargs["env"])
        raise OSError("起動境界で停止")

    if user is None:
        monkeypatch.delenv("RAYON_NUM_THREADS", raising=False)
        monkeypatch.delenv("RIPGREP_THREADS", raising=False)
    else:
        monkeypatch.setenv("RAYON_NUM_THREADS", user)
        monkeypatch.setenv("RIPGREP_THREADS", "3")
    if engine == "claude":
        captured = {**os.environ, **claude._build_options(str(tmp_path), "model", "high").env}
    elif engine == "agy":
        captured = cli_turn._child_env(None, "作業")
    else:
        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
        with pytest.raises(codex.AppServerError, match="failed to start"):
            await codex.JsonRpcProcess(_ignore_message, _ignore_message).start()
    assert captured["RAYON_NUM_THREADS"] == expected
    assert captured["RIPGREP_THREADS"] == ("2" if user is None else "3")


def test_inherited_drops_a_distribution_pythonpath_from_the_caller(tmp_path: pathlib.Path) -> None:
    distribution = tmp_path / "agents-server-plugin-root" / "agent-toolkit"
    (distribution / "agent_toolkit").mkdir(parents=True)
    (distribution / "agent_toolkit" / "__init__.py").write_text("", encoding="utf-8")
    caller = {"PATH": os.defpath, "PYTHONPATH": os.pathsep.join([str(distribution), str(tmp_path / "lib")])}
    assert child_environment.inherited(caller)["PYTHONPATH"] == str(tmp_path / "lib")
    assert "PYTHONPATH" not in child_environment.inherited({"PATH": os.defpath, "PYTHONPATH": str(distribution)})
    with runtime_environment.bind(runtime_environment.CallerContext(caller, tmp_path)):
        assert cli_turn._child_env(None, "")["PYTHONPATH"] == str(tmp_path / "lib")


def test_runner_does_not_leave_the_distribution_in_the_environment_under_the_agent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    root = pathlib.Path(runner.__file__).resolve().parents[2]
    seen: list[dict[str, str]] = []
    monkeypatch.setenv("PYTHONPATH", str(root))
    monkeypatch.setattr(sys, "argv", ["runner", "a2-one"])
    monkeypatch.setattr(runner.logging_config, "configure_logging", lambda: None)
    monkeypatch.setattr(runner.plugin_root_leases, "register_plugin_root_use", lambda _root: None)
    monkeypatch.setattr(runner, "run", lambda *_arguments: seen.append(dict(os.environ)) or 0)
    assert runner.main() == 0
    assert "PYTHONPATH" not in seen[0]


def test_provisional_exclusion_comes_only_from_its_own_launch_line(monkeypatch: pytest.MonkeyPatch) -> None:
    prompt = "洗い出しを頼む\n先行適用から除くWI: 2026/12/20261221-132149-003.md 20261220-000000-001.md\n"
    expected = {delegated_session.PROVISIONAL_EXCLUDE_ENV: "20261221-132149-003.md 20261220-000000-001.md"}
    assert delegated_session.launch_environment(prompt) == expected
    assert delegated_session.launch_environment("- `先行適用から除くWI: 20261221-132149-003.md`の行を置く\n") == {}
    assert delegated_session.launch_environment("先行適用から除くWI: 不正な名前.md\n") == {}
    monkeypatch.setenv(delegated_session.PROVISIONAL_EXCLUDE_ENV, "20261221-132149-003.md")
    assert delegated_session.PROVISIONAL_EXCLUDE_ENV not in child_environment.inherited()
    assert delegated_session.PROVISIONAL_EXCLUDE_ENV not in cli_turn._child_env(None, "")
    env = cli_turn._child_env(None, prompt)
    assert env[delegated_session.PROVISIONAL_EXCLUDE_ENV] == expected[delegated_session.PROVISIONAL_EXCLUDE_ENV]
    assert delegated_session.provisional_exclusions(env) == frozenset({"20261221-132149-003.md", "20261220-000000-001.md"})


@pytest.mark.asyncio
async def test_parallel_searches_inherit_separate_thread_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RIPGREP_THREADS", raising=False)
    first = child_environment.inherited()
    second = cli_turn._child_env(None, "検索")

    async def search(env: dict[str, str]) -> bytes:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "import os; print(os.environ['RIPGREP_THREADS'])",
            env=env,
            stdout=asyncio.subprocess.PIPE,
        )
        output, _ = await process.communicate()
        assert process.returncode == 0
        return output.strip()

    assert await asyncio.gather(search(first), search(second)) == [b"2", b"2"]
