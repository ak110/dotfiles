"""公開CLIを模した子プロセスでOpenCodeの開始・継続・終了・失敗と規範配送を検証する。"""

import asyncio
import json
import os
import pathlib
import stat
import sys
from typing import Any

import pytest

from agent_toolkit._agents_server import launch_prompts, mcp_tools, opencode, session_errors
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._agents_server.state import SessionState
from agent_toolkit._atk import config
from agent_toolkit._testing import agents_server_support, manager_conversation

_CREATE_PROCESS = asyncio.create_subprocess_exec


@pytest.mark.parametrize("launch_kind", ["delegate", "explore", "write", "shell"])
def test_shared_result_contract_is_delivered_once(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, launch_kind: opencode.LaunchKind
) -> None:
    """他のbackendと同じ起動の本文を渡し、共通返却契約は各プロンプトに1回だけ含める。"""
    monkeypatch.setattr(opencode.host_homes, "claude_config_dir", lambda: tmp_path / "claude")
    prompt = opencode.system_prompt(launch_kind)
    assert prompt.count(launch_prompts.result_contract()) == 1
    assert prompt.startswith(launch_prompts.launch_prompt(launch_kind))


_FAKE = """#!{python}
import json
import os
import sys

args = sys.argv[1:]
session = args[args.index("--session") + 1] if "--session" in args else "ses_example"
def emit(kind, **values):
    print(json.dumps(dict(type=kind, sessionID=session, **values)), flush=True)
# 本文を読む前に標準出力のパイプの容量を超えて書き、呼び出し側が入力と出力を並行して扱わなければ止まる形にする。
emit("step_start", part=dict(type="step-start", padding="x" * 200_000))
prompt = sys.stdin.buffer.read().decode("utf-8")
with open(os.environ["OPENCODE_CAPTURE"], "a", encoding="utf-8") as capture:
    capture.write(json.dumps(dict(args=args, stdin=prompt)) + "\\n")
if prompt.endswith("auth-failure") or "\\nauth-failure\\n" in prompt:
    emit("error", error=dict(name="ProviderAuthError", data=dict(message="authentication failed")))
    sys.exit(1)
if prompt.endswith("no-output") or "\\nno-output\\n" in prompt:
    sys.exit(0)
emit("text", part=dict(type="text", text="状態: completed\\n結果: " + prompt[-8:]))
emit("step_finish", part=dict(type="step-finish", reason="stop", cost=0.01, tokens=dict(total=30, input=20, output=10)))
"""


def _install_cli(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    """偽の`opencode`を置き、受け取った引数と標準入力の記録先を返す。  pyfltr: allow-comment

    WindowsではnpmのラッパーのとおりにPythonを呼ぶ`opencode.cmd`を置き、`cmd.exe`の層を通す。
    実環境で`opencode.cmd`を呼ぶmise shimの`opencode.exe`はCIにないため、`.cmd`の絶対パスを直接起動する。
    """
    directory = tmp_path / "bin"
    directory.mkdir()
    script = directory / "opencode"
    script.write_text(_FAKE.format(python=sys.executable), encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    if os.name == "nt":
        wrapper = directory / "opencode.cmd"
        wrapper.write_text(f'@ECHO off\n"{sys.executable}" "{script}" %*\n', encoding="utf-8")
        original = opencode.build_command
        monkeypatch.setattr(
            opencode.OpenCodeManager,
            "build_command",
            staticmethod(lambda *args: [str(wrapper), *original(*args)[1:]]),
        )
    capture = tmp_path / "received.jsonl"
    monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("OPENCODE_CAPTURE", str(capture))
    monkeypatch.setattr(opencode.host_homes, "claude_config_dir", lambda: tmp_path / "claude")
    return capture


def _received(capture: pathlib.Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in capture.read_text(encoding="utf-8").splitlines()]


async def _finished(manager: opencode.OpenCodeManager, session: SessionState) -> None:
    """backendの終了通知を、有限の待機で受け取る。"""
    async with manager._condition:
        await asyncio.wait_for(manager._condition.wait_for(lambda: session.terminal), timeout=10)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("configured", "model", "effort"),
    [
        ("local/qwen@high", "local/qwen", "high"),
        ("provider/family/medium", "provider/family/medium", "medium"),
        ("provider/family/medium@high", "provider/family/medium", "high"),
    ],
)
async def test_cli_start_reply_and_raw_record(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, configured: str, model: str, effort: str
) -> None:
    capture = _install_cli(tmp_path, monkeypatch)
    engine, selected_model, selected_effort = config.parse_stage_model_candidates(f"opencode:{configured}")[0]
    assert engine == "opencode"
    async with opencode.OpenCodeManager(log_directory=tmp_path / "logs") as manager:
        session = await manager.start("最初の依頼を処理", str(tmp_path), selected_model, selected_effort)
        await _finished(manager, session)
        assert session.status == "completed"
        assert session.engine == "opencode"
        assert session.agent_message.endswith("最初の依頼を処理")
        result = await manager.send_message(session, "継続の依頼を処理")
        assert result["delivery"] == "reply_started"
        await _finished(manager, session)
        assert session.status == "completed"
        assert session.agent_message.endswith("継続の依頼を処理")
        assert session.turn_seq == 2
    commands = [received["args"] for received in _received(capture)]
    assert "--session" not in commands[0]
    assert commands[1][commands[1].index("--session") + 1] == "ses_example"
    for command in commands:
        assert command[command.index("--model") + 1] == model
        assert command[command.index("--variant") + 1] == effort
        assert command[command.index("--format") + 1] == "json"
        assert "--auto" in command
    records = [json.loads(line) for line in (tmp_path / "logs" / "ses_example.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [record["type"] for record in records] == ["agent_toolkit_input", "step_start", "text", "step_finish"] * 2
    assert all(record["sessionID"] == "ses_example" for record in records if record["type"] != "agent_toolkit_input")
    assert records[0]["model"] == model
    assert records[0]["prompt"].endswith("最初の依頼を処理")
    assert records[4]["prompt"].endswith("継続の依頼を処理")


@pytest.mark.windows
@pytest.mark.asyncio
async def test_long_multiline_prompt_reaches_cli_through_stdin(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    capture = _install_cli(tmp_path, monkeypatch)
    prompts = [
        "\n".join([f"{name}の先頭", *(f'{index}行目 "引用" %PATH% & | ^' for index in range(10_000)), f"{name}の最終行"])
        for name in ("開始", "追送")
    ]
    async with opencode.OpenCodeManager() as manager:
        session = await manager.start(prompts[0], str(tmp_path), "local/qwen", "high")
        await _finished(manager, session)
        assert session.status == "completed", session.error
        await manager.send_message(session, prompts[1])
        await _finished(manager, session)
        assert session.status == "completed", session.error
    system = opencode.system_prompt("delegate")
    received = _received(capture)
    assert [entry["stdin"] for entry in received] == [f"{system}\n\n{prompt}" for prompt in prompts]
    options = ["run", "--model", "local/qwen", "--format", "json", "--auto", "--variant", "high"]
    assert [entry["args"] for entry in received] == [options, [*options, "--session", "ses_example"]]


@pytest.mark.windows
@pytest.mark.asyncio
async def test_cli_exiting_before_reading_prompt_reports_its_error(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opencode.host_homes, "claude_config_dir", lambda: tmp_path / "claude")
    command = [sys.executable, "-c", "import sys; sys.exit('unsupported option')"]
    monkeypatch.setattr(opencode.OpenCodeManager, "build_command", staticmethod(lambda *_args: command))
    async with opencode.OpenCodeManager() as manager:
        with pytest.raises(session_errors.DelegateBackendError, match="unsupported option"):
            await manager.start("長い本文\n" * 100_000, str(tmp_path), "local/qwen")


@pytest.mark.windows
@pytest.mark.asyncio
async def test_interrupt_ends_turn_while_prompt_is_unread(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opencode.host_homes, "claude_config_dir", lambda: tmp_path / "claude")
    code = 'import time; print(\'{"type":"step_start","sessionID":"ses_example"}\', flush=True); time.sleep(60)'
    monkeypatch.setattr(opencode.OpenCodeManager, "build_command", staticmethod(lambda *_args: [sys.executable, "-c", code]))
    async with opencode.OpenCodeManager() as manager:
        session = await manager.start("長い本文\n" * 100_000, str(tmp_path), "local/qwen")
        await asyncio.wait_for(manager.interrupt(session), timeout=20)
        assert session.status == "interrupted"


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt", ["auth-failure", "no-output"])
async def test_failed_turn_is_available_for_candidate_exclusion(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, prompt: str
) -> None:
    """認証失敗と本文なしの終了を、完了として受理せず候補の不成立として返す。"""
    _install_cli(tmp_path, monkeypatch)
    async with opencode.OpenCodeManager() as manager:
        session = await manager.start(prompt, str(tmp_path), "local/qwen")
        await _finished(manager, session)
        assert session.status == "failed"
        assert manager.unavailable_reason(session)


@pytest.mark.asyncio
async def test_missing_cli_and_missing_model_fail_start(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """CLI不在とモデル未指定を起動時の可用性の失敗として返す。"""
    monkeypatch.setenv("PATH", str(tmp_path / "absent"))
    monkeypatch.setattr(opencode.host_homes, "claude_config_dir", lambda: tmp_path / "claude")
    async with opencode.OpenCodeManager() as manager:
        with pytest.raises(session_errors.DelegateBackendError, match="failed to start OpenCode CLI"):
            await manager.start("依頼", str(tmp_path), "local/qwen")
        with pytest.raises(session_errors.DelegateBackendError, match="モデルが未設定"):
            await manager.start("依頼", str(tmp_path))


@pytest.mark.asyncio
async def test_cli_receives_all_plugin_and_user_rules(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    capture = _install_cli(tmp_path, monkeypatch)
    custom = tmp_path / "claude" / "rules" / "nested" / "custom.md"
    custom.parent.mkdir(parents=True)
    custom.write_text("この規範の配送を観測する。", encoding="utf-8")
    legacy = tmp_path / "claude" / "rules" / "agent-toolkit" / "legacy.md"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("回収対象の旧い規範。", encoding="utf-8")
    async with opencode.OpenCodeManager() as manager:
        session = await manager.start("規範の配送を確認", str(tmp_path), "local/qwen")
        await _finished(manager, session)
    prompt = _received(capture)[0]["stdin"]
    assert launch_prompts.launch_prompt("delegate") in prompt
    assert custom.read_text(encoding="utf-8") in prompt
    assert legacy.read_text(encoding="utf-8") not in prompt


@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.parametrize("case", ["empty", "ready", "auth-failure"])
async def test_public_start_uses_configured_candidate_and_fallback(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """公開startで候補の有無と順序を保ち、認証失敗なら次engineへ進む。"""
    capture = _install_cli(tmp_path, monkeypatch)

    async def launch_fake(*args: str, **kwargs: Any) -> asyncio.subprocess.Process:
        assert (pathlib.Path(args[0]).stem, args[1]) == ("opencode", "run")
        return await _CREATE_PROCESS(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch_fake)
    candidates = "claude:test/medium" if case == "empty" else "opencode:local/qwen/high,claude:test/medium"
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CHORES_FAST_MODEL", candidates)

    class ObservedBackend(agents_server_support.FakeBackend):
        async def start(self, *args: Any, **kwargs: Any) -> SessionState:
            session = await super().start(*args, **kwargs)
            session.observe_model_output()
            return session

    async with server_manager.AgentsServerManager(None) as current:
        actual = opencode.OpenCodeManager(current.sessions, current._condition)
        fallback = ObservedBackend(current.sessions, "claude")
        agents_server_support.install_backend(current, "opencode", actual)
        agents_server_support.install_backend(current, "claude", fallback)
        manager_conversation.use(monkeypatch, current)
        response = await mcp_tools.start(mode="explore", cwd=str(tmp_path), prompt=case)
        assert response["launch_identity"]["engine"] == ("opencode" if case == "ready" else "claude")
        assert len(fallback.start_calls) == (0 if case == "ready" else 1)
        assert capture.exists() is (case != "empty")
        if case == "auth-failure":
            assert response["excluded_candidates"][0]["engine"] == "opencode"
            assert "authentication failed" in response["excluded_candidates"][0]["reason"]
