import asyncio
import json
import os
import pathlib
import socket
import stat
import sys
from typing import Any

import pytest

from agent_toolkit._agents_server import agent_operations, launch_prompts, opencode, runner, runner_test, session_errors
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._agents_server.state import SessionState
from agent_toolkit._atk import config
from agent_toolkit._common import agents_db
from agent_toolkit._testing import agents_server_support, manager_conversation

_CREATE_PROCESS = asyncio.create_subprocess_exec


@pytest.mark.parametrize("launch_kind", ["delegate", "explore", "write", "shell"])
def test_shared_result_contract_is_delivered_once(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, launch_kind: opencode.LaunchKind
) -> None:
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
if prompt.endswith(("noisy", "noisy-failure", "noisy-result", "noisy-overflow")):
    sys.stderr.buffer.write(b"warning\\n" * (1100000 if prompt.endswith("overflow") else 125000) + b"FINAL-ERROR")
    if prompt.endswith(("noisy-failure", "noisy-overflow")):
        sys.exit(2)
if prompt.endswith("inherit"):
    import socket, subprocess
    with socket.create_connection(("127.0.0.1", int(os.environ["TEST_PORT"]))) as sock:
        code = "import socket,sys; socket.socket(fileno=int(sys.argv[1])).recv(1)"
        subprocess.Popen([sys.executable, "-c", code, str(sock.fileno())], pass_fds=(sock.fileno(),), stdout=subprocess.DEVNULL)
if prompt.endswith("compact"):
    emit("text", part=dict(synthetic=True, metadata=dict(compaction_continue=True)))
    emit("step_finish", part=dict(reason="stop"))
    emit("step_start")
if prompt.endswith("auth-failure") or "\\nauth-failure\\n" in prompt:
    emit("error", error=dict(name="ProviderAuthError", data=dict(message="authentication failed")))
    sys.exit(1)
if prompt.endswith("no-output") or "\\nno-output\\n" in prompt:
    sys.exit(0)
emit("text", part=dict(type="text", text="状態: completed\\n結果: " + prompt[-8:]))
emit("step_finish", part=dict(type="step-finish", reason="stop", cost=0.01, tokens=dict(total=30, input=20, output=10)))
"""


def _install_cli(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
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
    async with manager._condition:
        await manager._condition.wait_for(lambda: session.terminal)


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
    assert [entry["stdin"] for entry in received] == [f"{system}\n\n{prompts[0]}", prompts[1]]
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
    _install_cli(tmp_path, monkeypatch)
    async with opencode.OpenCodeManager() as manager:
        session = await manager.start(prompt, str(tmp_path), "local/qwen")
        await _finished(manager, session)
        assert session.status == "failed"
        assert manager.unavailable_reason(session)


@pytest.mark.asyncio
async def test_missing_cli_and_missing_model_fail_start(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", str(tmp_path / "absent"))
    monkeypatch.setattr(opencode.host_homes, "claude_config_dir", lambda: tmp_path / "claude")
    async with opencode.OpenCodeManager() as manager:
        with pytest.raises(session_errors.DelegateBackendError, match="failed to start OpenCode CLI"):
            await manager.start("依頼", str(tmp_path), "local/qwen")
        with pytest.raises(session_errors.DelegateBackendError, match="モデルが未設定"):
            await manager.start("依頼", str(tmp_path))


@pytest.mark.asyncio
@pytest.mark.windows
@pytest.mark.parametrize("prompt", ["noisy", "noisy-failure", "noisy-overflow"])
async def test_cli_drains_large_stderr(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, prompt: str) -> None:
    _install_cli(tmp_path, monkeypatch)
    async with opencode.OpenCodeManager() as manager:
        session = await manager.start(prompt, str(tmp_path), "local/qwen")
        await _finished(manager, session)
        if prompt != "noisy":
            assert session.status == "failed"
            expected = "8MiB" if prompt.endswith("overflow") else "FINAL-ERROR"
            assert session.error and expected in str(session.error)
        else:
            assert session.status == "completed"
            assert session.agent_message.endswith("noisy")


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="pass_fds")
async def test_inherited_stderr_does_not_hold_result(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_cli(tmp_path, monkeypatch)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.setblocking(False)
        monkeypatch.setenv("TEST_PORT", str(listener.getsockname()[1]))
        async with opencode.OpenCodeManager() as manager:
            session = await manager.start("inherit", str(tmp_path), "local/qwen")
            peer, _ = await asyncio.get_running_loop().sock_accept(listener)
            with peer:
                await _finished(manager, session)
                assert session.status == "completed"


@pytest.mark.asyncio
async def test_interrupted_compaction_restores_prompt(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    capture = _install_cli(tmp_path, monkeypatch)
    loop = asyncio.get_running_loop()
    async with opencode.OpenCodeManager() as manager:
        session = await manager.start("start", str(tmp_path), "local/qwen")
        await _finished(manager, session)
        append = manager._append_event
        interrupted = asyncio.Event()

        async def interrupt() -> None:
            await manager.interrupt(session)
            interrupted.set()

        def record(identifier: str, event: dict[str, Any]) -> None:
            append(identifier, event)
            if event.get("part", {}).get("metadata", {}).get("compaction_continue"):
                asyncio.run_coroutine_threadsafe(interrupt(), loop)
                asyncio.run_coroutine_threadsafe(asyncio.sleep(0), loop).result()

        monkeypatch.setattr(manager, "_append_event", record)
        await manager.send_message(session, "compact")
        await interrupted.wait()
        assert session.status == "interrupted"
        await manager.send_message(session, "next")
        await _finished(manager, session)
        assert launch_prompts.launch_prompt("delegate") in _received(capture)[-1]["stdin"]


@pytest.mark.asyncio
async def test_cli_receives_all_plugin_and_user_rules(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    capture = _install_cli(tmp_path, monkeypatch)
    custom = tmp_path / "claude" / "rules" / "nested" / "custom.md"
    custom.parent.mkdir(parents=True)
    custom.write_text("この規範の配送を観測する。", encoding="utf-8")
    broken = custom.with_name("broken.md")
    broken.write_bytes(b"\xff")
    legacy = tmp_path / "claude" / "rules" / "agent-toolkit" / "legacy.md"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("回収対象の旧い規範。", encoding="utf-8")
    async with opencode.OpenCodeManager() as manager:
        session = await manager.start("規範の配送を確認", str(tmp_path), "local/qwen")
        await _finished(manager, session)
        assert str(broken) in caplog.text
        await manager.send_message(session, "追送")
        await _finished(manager, session)
        broken.write_text("復旧した規範", encoding="utf-8")
        await manager.send_message(session, "compact")
        await _finished(manager, session)
        await manager.send_message(session, "圧縮後")
        await _finished(manager, session)
    prompt, reply, changed, restored = [record["stdin"] for record in _received(capture)]
    assert reply == "追送"
    assert "復旧した規範" in changed
    assert "復旧した規範" in restored and launch_prompts.launch_prompt("delegate") in restored
    assert launch_prompts.launch_prompt("delegate") in prompt
    assert custom.read_text(encoding="utf-8") in prompt
    assert legacy.read_text(encoding="utf-8") not in prompt


@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.parametrize("case", ["empty", "ready", "auth-failure"])
async def test_public_start_uses_configured_candidate_and_fallback(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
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

    async with server_manager.AgentsServerManager() as current:
        actual = opencode.OpenCodeManager(current.sessions, current._condition)
        fallback = ObservedBackend(current.sessions, "claude")
        agents_server_support.install_backend(current, "opencode", actual)
        agents_server_support.install_backend(current, "claude", fallback)
        manager_conversation.use(monkeypatch, current)
        response = await agent_operations.start(mode="explore", cwd=str(tmp_path), prompt=case)
        assert response["launch_identity"]["engine"] == ("opencode" if case == "ready" else "claude")
        assert len(fallback.start_calls) == (0 if case == "ready" else 1)
        assert capture.exists() is (case != "empty")
        if case == "auth-failure":
            assert response["excluded_candidates"][0]["engine"] == "opencode"
            assert "authentication failed" in response["excluded_candidates"][0]["reason"]


# OpenCode 1.19.6の`run --format json`を、応答を固定した接続先につないで得た出力から、判定に使う項目だけを残した記録。
# pyfltr: allow-comment(外部制約)
_OVERFLOW = {"type": "error", "error": {"name": "ContextOverflowError", "data": {"message": "Input exceeds context window"}}}
_API_ERROR = {"type": "error", "error": {"name": "APIError", "data": {"message": "bad request example", "statusCode": 400}}}
_CONTINUE = {
    "type": "text",
    "part": {
        "type": "text",
        "synthetic": True,
        "metadata": {"compaction_continue": True},
        "text": "Continue if you have next steps, or stop and ask for clarification if you are unsure how to proceed.",
    },
}
_START = {"type": "step_start", "part": {"type": "step-start"}}
_TOOL = {"type": "tool_use", "part": {"type": "tool", "tool": "bash", "state": {"status": "completed", "input": {}}}}
_KILLED = {"signal": "SIGKILL"}
_POSIX_SIGNAL = pytest.mark.skipif(os.name == "nt", reason="POSIXの強制終了のシグナルを使う")
_FINAL = "状態: completed\n結果: 完了\n"

_REPLAY = """#!{python}
import json
import os
import signal
import sys
import time

sys.stdin.buffer.read()
turns = json.loads(open(os.environ["OPENCODE_REPLAY"], encoding="utf-8").read())
events, code = turns[1 if "--session" in sys.argv else 0]
for event in events:
    if "sleep" in event:
        time.sleep(event["sleep"])
    elif "wait" in event:
        while not os.path.exists(event["wait"]):
            time.sleep(0.01)
    elif "signal" in event:
        os.kill(os.getpid(), getattr(signal, event["signal"]))
    else:
        print(json.dumps(dict(event, sessionID="ses_example")), flush=True)
sys.exit(code)
"""


def _text(text: str) -> dict[str, Any]:
    return {"type": "text", "part": {"type": "text", "text": text}}


def _finish(reason: str = "stop") -> dict[str, Any]:
    return {"type": "step_finish", "part": {"type": "step-finish", "reason": reason, "tokens": {"total": 15}}}


_WORK = [_START, _text("作業中\n"), _TOOL, _finish("tool-calls")]
_CUT = [_START, _OVERFLOW, _text("途中で切れた本文")]
_SUMMARY = [_START, _text("状態: completed\n結果: 圧縮の要約"), _finish()]
_ANSWER = [_START, _text(_FINAL), _finish()]


def _replay(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, *turns: tuple[list[dict[str, Any]], int]) -> None:
    script = tmp_path / "replay.py"
    script.write_text(_REPLAY.format(python=sys.executable), encoding="utf-8")
    record = tmp_path / "replay.json"
    record.write_text(json.dumps(turns), encoding="utf-8")
    monkeypatch.setenv("OPENCODE_REPLAY", str(record))
    monkeypatch.setattr(opencode.host_homes, "claude_config_dir", lambda: tmp_path / "claude")
    build = opencode.build_command
    monkeypatch.setattr(
        opencode.OpenCodeManager,
        "build_command",
        staticmethod(lambda *args: [sys.executable, str(script), *build(*args)[1:]]),
    )


@pytest.mark.windows
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("events", "message"),
    [
        pytest.param([*_CUT, *_SUMMARY, _CONTINUE, *_ANSWER], _FINAL, id="partial-text"),
        pytest.param([*_WORK, _OVERFLOW, *_SUMMARY, _CONTINUE, *_ANSWER], f"作業中\n{_FINAL}", id="after-tool"),
        pytest.param([_OVERFLOW, *_SUMMARY, *_ANSWER], _FINAL, id="request-replayed-without-notice"),
    ],
)
async def test_turn_that_continues_after_an_error_returns_only_the_answer(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, events: list[dict[str, Any]], message: str
) -> None:
    _replay(tmp_path, monkeypatch, (events, 1))
    async with opencode.OpenCodeManager() as manager:
        session = await manager.start("依頼", str(tmp_path), "local/qwen")
        await _finished(manager, session)
    assert (session.status, session.error, session.agent_message) == ("completed", None, message)


@pytest.mark.asyncio
@pytest.mark.parametrize("answered", [False, True])
async def test_compaction_without_an_error_keeps_its_summary_out_of_the_result(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, answered: bool
) -> None:
    before, after = (_ANSWER, [_START, _finish()]) if answered else (_WORK, _ANSWER)
    _replay(tmp_path, monkeypatch, ([*before, *_SUMMARY, _CONTINUE, *after], 0))
    async with opencode.OpenCodeManager() as manager:
        session = await manager.start("依頼", str(tmp_path), "local/qwen")
        await _finished(manager, session)
    assert (session.status, session.agent_message) == ("completed", _FINAL if answered else f"作業中\n{_FINAL}")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "events",
    [
        pytest.param([*_WORK, _OVERFLOW, *_SUMMARY], id="summary-only"),
        pytest.param([*_WORK, _OVERFLOW, *_SUMMARY, _CONTINUE, _START, _finish()], id="empty-answer"),
    ],
)
async def test_missing_answer_after_compaction_is_reported_as_lost(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, events: list[dict[str, Any]]
) -> None:
    _replay(tmp_path, monkeypatch, (events, 1))
    async with opencode.OpenCodeManager() as manager:
        session = await manager.start("依頼", str(tmp_path), "local/qwen")
        await _finished(manager, session)
    assert (session.status, session.agent_message) == ("failed", "作業中\n")
    assert "結果が失われた" in session.error["message"] and "追送" in session.error["next_action"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("events", "code", "reason"),
    [
        pytest.param([*_ANSWER, _API_ERROR], 1, "bad request example", id="text-error"),
        pytest.param([_API_ERROR, *_ANSWER], 1, "bad request example", id="other-error"),
        pytest.param([_OVERFLOW, _API_ERROR, *_ANSWER], 1, "bad request example", id="error-during-compaction"),
        pytest.param([_API_ERROR, _OVERFLOW, *_SUMMARY, *_ANSWER], 1, "bad request example", id="error-before-compaction"),
        pytest.param([*_ANSWER, _API_ERROR], 0, "bad request example", id="text-error-exit-0"),
        pytest.param(_CUT, 1, "ContextOverflowError", id="error-text"),
        pytest.param([*_WORK, _OVERFLOW, _TOOL], 1, "ContextOverflowError", id="error-tool"),
        pytest.param([*_CUT, *_SUMMARY, _CONTINUE, _START, _API_ERROR], 1, "bad request example", id="second-error"),
        pytest.param([*_ANSWER], 3, "exit=3", id="nonzero-exit"),
        pytest.param([*_CUT, *_SUMMARY, _CONTINUE, *_WORK], 1, "exit=1", id="stopped-while-working"),
        pytest.param([*_CUT, _KILLED], 0, "ContextOverflowError", id="error-text-killed", marks=_POSIX_SIGNAL),
        pytest.param([*_CUT, *_SUMMARY, _KILLED], 0, "exit=-9", id="killed-after-compaction", marks=_POSIX_SIGNAL),
    ],
)
async def test_turn_without_a_successful_end_fails_with_its_cause(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, events: list[dict[str, Any]], code: int, reason: str
) -> None:
    _replay(tmp_path, monkeypatch, (events, code))
    async with opencode.OpenCodeManager() as manager:
        session = await manager.start("依頼", str(tmp_path), "local/qwen")
        await _finished(manager, session)
    assert session.status == "failed" and reason in session.error["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupted", [False, True])
async def test_error_of_an_ended_turn_does_not_reach_the_followup(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, interrupted: bool
) -> None:
    first = [*_CUT, {"sleep": 60}] if interrupted else _CUT
    _replay(tmp_path, monkeypatch, (first, 1), (_ANSWER, 0))
    async with opencode.OpenCodeManager() as manager:
        session = await manager.start("依頼", str(tmp_path), "local/qwen")
        if interrupted:
            async with manager._condition:
                await manager._condition.wait_for(lambda: bool(session.agent_message))
            await manager.interrupt(session)
        await _finished(manager, session)
        assert session.status == ("interrupted" if interrupted else "failed")
        await manager.send_message(session, "続き")
        await _finished(manager, session)
    assert (session.status, session.error, session.agent_message) == ("completed", None, _FINAL)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("events", "reason"),
    [
        pytest.param([*_WORK, _START, _API_ERROR, _text("途中")], "bad request example", id="unrecovered"),
        pytest.param([_API_ERROR, _START, _text("途中")], "bad request example", id="fatal"),
        pytest.param([*_CUT, _START, _text("途中")], None, id="continuing"),
        pytest.param([*_CUT, *_SUMMARY, _CONTINUE, _START, _text("途中")], None, id="recovered"),
    ],
)
async def test_interrupt_keeps_an_error_that_the_turn_has_not_continued_from(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, events: list[dict[str, Any]], reason: str | None
) -> None:
    _replay(tmp_path, monkeypatch, ([*events, {"sleep": 60}], 0))
    async with opencode.OpenCodeManager() as manager:
        session = await manager.start("依頼", str(tmp_path), "local/qwen")
        async with manager._condition:
            await manager._condition.wait_for(lambda: session.progress == "途中")
        await manager.interrupt(session)
    assert session.status == "interrupted"
    assert session.error is None if reason is None else reason in session.error["message"]


def _order_runner_around_the_error(monkeypatch: pytest.MonkeyPatch, looked: pathlib.Path | None) -> None:
    handled: list[str] = []
    process_event = opencode.OpenCodeManager.process_event
    step = runner.Runner._step

    async def handle(self: opencode.OpenCodeManager, session: SessionState, payload: dict[str, Any]) -> bool:
        result = await process_event(self, session, payload)
        if handled or payload["type"] == "error":
            handled.append(payload["type"])
        return result

    async def look(self: runner.Runner) -> bool:
        if looked is None and len(handled) == 1:
            return False
        sees_error = bool(handled) and all(task.done() for task in self._all_tasks())
        result = await step(self)
        if looked is not None and sees_error:
            looked.touch()
        return result

    monkeypatch.setattr(opencode.OpenCodeManager, "process_event", handle)
    monkeypatch.setattr(runner.Runner, "_step", look)


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.parametrize(
    ("looks_between", "continues"),
    [
        pytest.param(False, False, id="ends-before-the-runner-looks"),
        pytest.param(False, True, id="continues-before-the-runner-looks"),
        pytest.param(True, True, id="continues-after-the-runner-looks"),
    ],
)
def test_runner_waits_for_the_process_to_decide_after_an_error(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, looks_between: bool, continues: bool
) -> None:
    looked = tmp_path / "looked"
    pause = [{"wait": str(looked)}] if looks_between else []
    rest = [*_SUMMARY, _CONTINUE, *_ANSWER] if continues else []
    _replay(tmp_path, monkeypatch, ([*_WORK, _START, _OVERFLOW, *pause, _text("途中"), *rest], 1))
    _order_runner_around_the_error(monkeypatch, looked if looks_between else None)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _CREATE_PROCESS)
    monkeypatch.setattr(runner, "stop_leftovers", lambda _run_id: [])
    monkeypatch.setattr(runner, "POLL_SECONDS", 0.01)
    runner_test._create(tmp_path, model_type="opencode:local/qwen@high")
    assert runner.run(runner_test._AGENT) == 0
    with agents_db.connect() as connection:
        (report,) = agents_db.pending_reports(connection, [runner_test._AGENT])
    result = json.loads(report["body"])
    if continues:
        assert (result["status"], result["agent_message"]) == ("completed", f"作業中\n{_FINAL}")
    else:
        assert result["status"] == "failed" and "ContextOverflowError" in result["error"]["message"]
