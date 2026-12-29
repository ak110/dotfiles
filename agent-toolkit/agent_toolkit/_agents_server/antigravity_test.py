import asyncio
import json
import os
import pathlib
import stat
import sys
from textwrap import indent
from typing import Any

import pytest

from agent_toolkit._agents_server import (
    antigravity,
    caller_identity,
    engine_types,
    launch_prompts,
    mcp_tools,
    plugin_root,
    session_errors,
    shared_roots,
)
from agent_toolkit._agents_server import state as shared_state
from agent_toolkit._common import delivery_class, mcp_environment, runtime_environment, state_paths
from agent_toolkit._common.next_action import NEXT_ACTION_PREFIX, ActionableError

_FAKE_AGY = """#!{python}
import json
import sys

args = sys.argv[1:]
assert args == ["acp", "--dangerously-skip-permissions"]
conversation = "conv-1"
system = ""

def emit(**fields):
    print(json.dumps({{"jsonrpc": "2.0", **fields}}), flush=True)

def update(kind, **fields):
    emit(method="session/update", params={{"sessionId": conversation, "update": {{"sessionUpdate": kind, **fields}}}})

for line in sys.stdin:
    message = json.loads(line)
    assert message["jsonrpc"] == "2.0"
    params = message.get("params", {{}})
    match message["method"]:
        case "initialize":
            assert params["protocolVersion"] == 1
            emit(id=message["id"], result={{"protocolVersion": 1, "agentCapabilities": {{"loadSession": True}}}})
        case "session/new":
            system = params["_meta"]["antigravity"]["systemPrompt"]["append"]
            emit(id=message["id"], result={{"sessionId": conversation}})
        case "session/load":
            conversation = params["sessionId"]
            emit(id=message["id"], result={{}})
        case "session/set_config_option":
            assert params["configId"] in {{"model", "thought_level", "mode"}}
            emit(id=message["id"], result={{}})
        case "session/prompt":
            prompt = params["prompt"][0]["text"]
            if prompt.endswith(("noisy", "noisy-failure", "noisy-result", "noisy-overflow")):
                sys.stderr.buffer.write(b"warning\\n" * (1100000 if prompt.endswith("overflow") else 125000) + b"FINAL-ERROR")
                if prompt.endswith(("noisy-failure", "noisy-overflow")):
                    sys.exit(2)
            response = "状態: completed\\n結果: " + prompt[-20:]
            update("usage_update", used=100, size=8192)
            if prompt == "中断する作業":
                update("agent_message_chunk", content={{"type": "text", "text": "途中の出力"}})
                cancel = json.loads(sys.stdin.readline())
                assert cancel["method"] == "session/cancel" and cancel["params"]["sessionId"] == conversation
                emit(id=message["id"], result={{"stopReason": "cancelled"}})
            else:
                update("agent_message_chunk", content={{"type": "text", "text": response}})
                emit(id=message["id"], result={{"stopReason": "max_tokens" if prompt == "noisy-result" else "end_turn"}})
"""


@pytest.mark.asyncio
async def test_cli_inherits_prepared_conversation_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    for name in mcp_environment._NON_INHERITABLE_NAMES:
        monkeypatch.setenv(name.upper(), "source-context")
    mcp_tools._prepare_child_environment()
    captured: dict[str, str] = {}
    monkeypatch.setattr(antigravity, "_delegation_binary", lambda _environment: "agy")

    async def spawn(*_args: Any, **kwargs: Any) -> Any:
        captured.update(kwargs["env"])
        raise OSError("環境観測完了")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    async with antigravity.AntigravityManager(root_session_id="selected-owner") as backend:
        with pytest.raises(session_errors.DelegateBackendError, match="環境観測完了"):
            await backend.start("環境確認", str(tmp_path))
        forbidden = mcp_environment._NON_INHERITABLE_NAMES - {
            "ai_agent",
            "agent_toolkit_owner_session",
            "agent_toolkit_delegated_session",
            "agent_toolkit_status_host_session",
            "agent_toolkit_delegated_plugin_root",
        }
        assert not forbidden.intersection(name.casefold() for name in captured)
        assert captured["AGENT_TOOLKIT_DELEGATED_PLUGIN_ROOT"] == str(plugin_root.SERVER_PLUGIN_ROOT)
        assert captured["AGENT_TOOLKIT_OWNER_SESSION"] == "selected-owner"
        assert captured["AGENT_TOOLKIT_DELEGATED_SESSION"] == "1"
        assert captured["AI_AGENT"] == "1"
        assert captured["AGENT_TOOLKIT_STATUS_HOST_SESSION"] != "source-context"
        assert "ANTIGRAVITY_CONVERSATION_ID" not in captured
        assert captured.get("AGY_CLI_DISABLE_AUTO_UPDATE") == ("true" if sys.platform == "win32" else None)


def _install_fake_agy(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "agy"
    fake.write_text(_FAKE_AGY.format(python=sys.executable), encoding="utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(antigravity.host_homes.claude_config_dir()))
    monkeypatch.setenv("USERPROFILE" if os.name == "nt" else "HOME", str(tmp_path / "agy-home"))
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    return fake


@pytest.mark.asyncio
@pytest.mark.windows
@pytest.mark.parametrize("prompt", ["noisy", "noisy-failure", "noisy-overflow", "noisy-result"])
async def test_acp_with_large_stderr(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, prompt: str) -> None:
    script = _install_fake_agy(tmp_path, monkeypatch)
    monkeypatch.setattr(antigravity, "_delegation_binary", lambda _env: sys.executable)
    monkeypatch.setattr(
        antigravity.AntigravityManager,
        "build_command",
        staticmethod(lambda *_args: [sys.executable, str(script), "acp", "--dangerously-skip-permissions"]),
    )
    async with antigravity.AntigravityManager() as backend:
        session = await backend.start(prompt, str(tmp_path))
        async with backend._condition:
            await backend._condition.wait_for(lambda: session.terminal)
        if prompt != "noisy":
            assert session.status == "failed"
            expected = "8MiB" if prompt.endswith("overflow") else "FINAL-ERROR"
            assert session.error and expected in str(session.error)
        else:
            assert session.status == "completed"
            assert session.agent_message.endswith("noisy")


@pytest.mark.asyncio
async def test_explore_reaches_cli_on_start_and_resume(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install_fake_agy(tmp_path, monkeypatch)
    source = fake.read_text(encoding="utf-8")
    assert source.count("prompt[-20:]") == 1
    fake.write_text(source.replace("prompt[-20:]", 'prompt[-20:] + "\\n状態: completed"'), encoding="utf-8")
    async with antigravity.AntigravityManager() as backend:
        session = await backend.start("GitとPythonと読取MCPで調査", str(tmp_path), launch_kind="explore")
        while not session.terminal:
            await asyncio.sleep(0.01)
        assert session.agent_message.endswith("GitとPythonと読取MCPで調査\n状態: completed")
        resumed = await backend.resume(
            session.session_id, shared_state.ResumePrompt("同じ調査を継続"), str(tmp_path), launch_kind="explore"
        )
        while not resumed.terminal:
            await asyncio.sleep(0.01)
        assert resumed.session_id == session.session_id
        assert resumed.agent_message.endswith("同じ調査を継続\n状態: completed")


@pytest.mark.parametrize(
    ("reason", "message", "expected_status"),
    [
        ("end_turn", "整えた", "completed"),
        ("cancelled", "途中の出力", "interrupted"),
        ("max_tokens", "途中の出力", "failed"),
        ("end_turn", "", "failed"),
    ],
)
def test_result_values_maps_status(reason: str, message: str, expected_status: str) -> None:
    session = shared_state.SessionState(session_id="conv-1", cwd=".", engine="agy", agent_message=message)
    assert antigravity.result_values(session, {"stopReason": reason})["status"] == expected_status


def test_decode_event_ignores_non_json_lines() -> None:
    assert antigravity.decode_event(b"\n") is None
    assert antigravity.decode_event(b"loading...\n") is None
    assert antigravity.decode_event(b'{"type": "init"}\n') == {"type": "init"}


def test_start_reports_missing_cli_with_installation_action(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_agy(tmp_path, monkeypatch)
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))

    async def scenario() -> None:
        async with antigravity.AntigravityManager() as manager:
            await manager.start("原稿を推敲して", str(tmp_path), "gemini-3.8-flash", "medium")

    with pytest.raises(session_errors.ActionableRuntimeError, match="agyが見つかりません") as raised:
        asyncio.run(scenario())
    assert "導入" in raised.value.next_action and "PATH" in raised.value.next_action


def test_delegate_prompt_carries_language_condition(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install_fake_agy(tmp_path, monkeypatch)
    captured = tmp_path / "prompt.txt"
    fake.write_text(
        _FAKE_AGY.format(python=sys.executable).replace(
            '            emit(id=message["id"], result={"sessionId": conversation})\n',
            f'            open({str(captured)!r}, "w", encoding="utf-8").write(system)\n'
            '            emit(id=message["id"], result={"sessionId": conversation})\n',
        ),
        encoding="utf-8",
    )

    async def scenario() -> None:
        async with antigravity.AntigravityManager() as manager:
            session = await manager.start("原稿を推敲して", str(tmp_path), "gemini-3.8-flash", "medium")
            while not session.terminal:
                await asyncio.sleep(0.02)
            await manager.close()

    asyncio.run(scenario())

    prompt = captured.read_text(encoding="utf-8")
    assert prompt.startswith(launch_prompts.launch_prompt("delegate", auto_resume=False))
    assert launch_prompts.base_instructions() in prompt
    assert "原稿を推敲して" not in prompt


def test_send_message_starts_a_new_turn_on_the_same_conversation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fake_agy(tmp_path, monkeypatch)

    async def scenario() -> tuple[engine_types.CliReply, shared_state.SessionState]:
        async with antigravity.AntigravityManager() as manager:
            session = await manager.start("原稿を推敲して", str(tmp_path))
            while not session.terminal:
                await asyncio.sleep(0.02)
            delivery = await manager.send_message(session, "続けて短くして")
            while not session.terminal:
                await asyncio.sleep(0.02)
            await manager.close()
            return delivery, session

    delivery, session = asyncio.run(scenario())

    assert delivery["delivery"] == "reply_started"
    assert session.session_id == "conv-1"
    assert session.engine == "agy"
    assert session.status == "completed"
    assert session.turn_seq == 2
    assert session.agent_message.endswith("続けて短くして")


def test_each_turn_records_its_cli_process(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install_fake_agy(tmp_path, monkeypatch)
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / "state")
    gates = tmp_path / "executor-gates"
    gates.mkdir()
    marker = "for line in sys.stdin:"
    waiting = f"""
import os
import pathlib
import time

gates = pathlib.Path({str(gates)!r})
(gates / (str(os.getpid()) + ".waiting")).touch()
"""
    output_marker = '            update("usage_update"'
    wait_for_registration = """
deadline = time.monotonic() + 10
while not (gates / str(os.getpid())).exists():
    if time.monotonic() >= deadline:
        raise TimeoutError("PID記録完了の通知が届かない")
    time.sleep(0.01)
"""
    source = fake.read_text(encoding="utf-8")
    assert source.count(marker) == source.count(output_marker) == 1
    source = source.replace(marker, waiting + marker)
    fake.write_text(
        source.replace(output_marker, indent(wait_for_registration, " " * 12) + output_marker),
        encoding="utf-8",
    )
    original_attach = antigravity.AntigravityManager._attach_session

    async def attach_and_release(
        manager: antigravity.AntigravityManager,
        session: shared_state.SessionState,
        process: asyncio.subprocess.Process,
        turn_seq: int,
    ) -> None:
        async def wait_for_child() -> None:
            while not (gates / f"{process.pid}.waiting").exists():
                await asyncio.sleep(0.01)

        await wait_for_child()
        await original_attach(manager, session, process, turn_seq)
        assert session.executor_process is not None and session.executor_process.pid == process.pid
        (gates / str(process.pid)).touch()

    monkeypatch.setattr(antigravity.AntigravityManager, "_attach_session", attach_and_release)

    async def scenario() -> tuple[object, object]:
        async with antigravity.AntigravityManager() as manager:
            session = await manager.start("原稿を推敲して", str(tmp_path))
            while not session.terminal:
                await asyncio.sleep(0.02)
            first = session.executor_process
            await manager.send_message(session, "続けて短くして")
            while not session.terminal:
                await asyncio.sleep(0.02)
            await manager.close()
            return first, session.executor_process

    first, second = asyncio.run(scenario())

    assert first is not None and second is not None and first != second


def test_stream_events_are_saved_across_turns(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_agy(tmp_path, monkeypatch)
    log_directory = tmp_path / "logs"

    async def scenario() -> None:
        async with antigravity.AntigravityManager(log_directory=log_directory) as manager:
            session = await manager.start("最初の依頼", str(tmp_path))
            while not session.terminal:
                await asyncio.sleep(0.02)
            await manager.send_message(session, "次の依頼")
            while not session.terminal:
                await asyncio.sleep(0.02)
            await manager.close()

    asyncio.run(scenario())

    records = [json.loads(line) for line in (log_directory / "conv-1.jsonl").read_text().splitlines()]
    updates = [record["params"]["update"] for record in records if record.get("method") == "session/update"]
    assert [item["sessionUpdate"] for item in updates] == ["usage_update", "agent_message_chunk"] * 2
    assert updates[1]["content"]["text"].endswith("最初の依頼")
    assert updates[3]["content"]["text"].endswith("次の依頼")
    assert stat.S_IMODE(log_directory.stat().st_mode) == 0o700
    assert stat.S_IMODE((log_directory / "conv-1.jsonl").stat().st_mode) == 0o600


@pytest.mark.asyncio
async def test_duplicate_conversation_keeps_event_log_and_allows_explicit_resume(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fake_agy(tmp_path, monkeypatch)
    directory = tmp_path / "logs"
    directory.mkdir()
    log = directory / "conv-1.jsonl"
    log.write_text("既存ログ\n", encoding="utf-8")
    old = shared_state.SessionState("conv-1", str(tmp_path), engine="agy")
    async with antigravity.AntigravityManager({old.session_id: old}, log_directory=directory) as backend:
        with pytest.raises(ActionableError, match="duplicate session_id"):
            await backend.start("重複確認", str(tmp_path))
        assert backend.sessions[old.session_id] is old
        assert log.read_text(encoding="utf-8") == "既存ログ\n"
        prompt = shared_state.ResumePrompt("再開")
        resumed = await backend.resume(old.session_id, prompt, str(tmp_path))
        assert resumed.session_id == old.session_id
        assert prompt.delivery == "reply_started"


def test_event_log_write_failure_does_not_fail_session(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _install_fake_agy(tmp_path, monkeypatch)
    log_directory = tmp_path / "logs"

    original_mkdir = pathlib.Path.mkdir

    def fail_mkdir(
        path: pathlib.Path,
        mode: int = 0o777,
        parents: bool = False,
        exist_ok: bool = False,
    ) -> None:
        if path == log_directory:
            raise OSError("disk full")
        original_mkdir(path, mode=mode, parents=parents, exist_ok=exist_ok)

    monkeypatch.setattr(pathlib.Path, "mkdir", fail_mkdir)

    async def scenario() -> shared_state.SessionState:
        async with antigravity.AntigravityManager(log_directory=log_directory) as manager:
            session = await manager.start("依頼", str(tmp_path))
            while not session.terminal:
                await asyncio.sleep(0.02)
            await manager.close()
            return session

    with caplog.at_level("WARNING", logger="agent-toolkit.agents-server.antigravity"):
        session = asyncio.run(scenario())

    assert session.status == "completed"
    assert "イベントログへの書き込みに失敗" in caplog.text


def test_send_message_refuses_to_replace_an_unreachable_turn() -> None:
    session = shared_state.SessionState(session_id="conv-1", cwd=".", engine="agy", status="running")

    async def scenario() -> None:
        async with antigravity.AntigravityManager() as manager:
            with pytest.raises(ValueError, match="turn has not finished") as raised:
                await manager.send_message(session, "続けて")
            assert isinstance(raised.value, ActionableError)
            assert delivery_class.classify(raised.value) == delivery_class.RESENDABLE
            assert f"{NEXT_ACTION_PREFIX}`atk agents wait`" in raised.value.message

    asyncio.run(scenario())


def test_model_output_step_is_observed_and_notified(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gate_dir = tmp_path / "gates"
    gate_dir.mkdir()
    fake = _install_fake_agy(tmp_path, monkeypatch)
    source = fake.read_text(encoding="utf-8")
    marker = '            update("usage_update"'
    waiting = f"""
import pathlib
import time
gate_dir = pathlib.Path({str(gate_dir)!r})
update("user_message_chunk", content={{"type": "text", "text": "入力"}})
while not (gate_dir / "output").exists():
    time.sleep(0.01)
update("agent_thought_chunk")
while not (gate_dir / "finish").exists():
    time.sleep(0.01)
"""
    assert source.count(marker) == 1
    fake.write_text(source.replace(marker, indent(waiting, " " * 12) + marker), encoding="utf-8")
    monkeypatch.setattr(antigravity, "_delegation_binary", lambda _env: str(fake))
    log_directory = tmp_path / "logs"

    async def scenario() -> tuple[bool, bool]:
        condition = asyncio.Condition()
        async with antigravity.AntigravityManager(condition=condition, log_directory=log_directory) as manager:
            session = await manager.start("調査して", str(tmp_path))
            log_file = log_directory / "conv-1.jsonl"
            while not log_file.exists() or len(log_file.read_text(encoding="utf-8").splitlines()) < 3:
                await asyncio.sleep(0.01)
            before_output = session.model_output_observed
            (gate_dir / "output").touch()
            async with condition:
                await condition.wait_for(lambda: session.model_output_observed)
            after_output = session.model_output_observed
            (gate_dir / "finish").touch()
            while not session.terminal:
                await asyncio.sleep(0.02)
            await manager.close()
            return before_output, after_output

    before_output, after_output = asyncio.run(scenario())

    assert not before_output
    assert after_output


def test_start_reply_and_resume_share_writer(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install_fake_agy(tmp_path, monkeypatch)
    captured = tmp_path / "roots.jsonl"
    fake.write_text(
        _FAKE_AGY.format(python=sys.executable).replace(
            "import sys\n",
            f'import sys\nimport os\nif sys.argv[1:] != ["--version"]:\n'
            f'    with open({str(captured)!r}, "a", encoding="utf-8") as stream:\n'
            '        stream.write(json.dumps([os.environ["AGENT_TOOLKIT_OWNER_SESSION"],'
            ' os.environ.get("AGENT_TOOLKIT_STATUS_HOST_SESSION")]) + "\\n")\n',
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_TOOLKIT_OWNER_SESSION", "other-root")
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)

    async def scenario() -> None:
        async with antigravity.AntigravityManager(root_session_id="manager-root") as manager:
            session = await manager.start("最初の依頼", str(tmp_path))
            while not session.terminal:
                await asyncio.sleep(0.02)
            await manager.send_message(session, "続行")
            while not session.terminal:
                await asyncio.sleep(0.02)
        async with antigravity.AntigravityManager(root_session_id="manager-root") as replacement:
            resumed = await replacement.resume(session.session_id, "再開", str(tmp_path), turn_seq=session.turn_seq)
            while not resumed.terminal:
                await asyncio.sleep(0.02)

    asyncio.run(scenario())
    observations = [json.loads(line) for line in captured.read_text(encoding="utf-8").splitlines()]
    writer = observations[0][1]
    assert isinstance(writer, str) and writer not in {"manager-root", "conv-1"}
    assert observations == [["manager-root", writer]] * 3
    shell = {
        "AGENT_TOOLKIT_OWNER_SESSION": "manager-root",
        "AGENT_TOOLKIT_DELEGATED_SESSION": "1",
        "AGENT_TOOLKIT_STATUS_HOST_SESSION": writer,
        "ANTIGRAVITY_CONVERSATION_ID": "conv-1",
    }
    assert shared_roots.resolve_status_owner_identity(shell, tmp_path) == shared_roots.StatusFileIdentity(
        "manager-root", f"{writer}.json", writer
    )


def test_agy_mcp_and_shell_are_one_conversation(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    mcp_env = {
        "AGENT_TOOLKIT_OWNER_SESSION": "manager-root",
        "AGENT_TOOLKIT_DELEGATED_SESSION": "1",
        "AGENT_TOOLKIT_STATUS_HOST_SESSION": "writer",
    }
    shell = dict(mcp_env, ANTIGRAVITY_CONVERSATION_ID="conv")
    shared_roots.write_host_alias("manager-root", "writer", "conv", tmp_path)
    identity = shared_roots.StatusFileIdentity("manager-root", "writer.json", "writer")
    for env in (mcp_env, shell):
        assert shared_roots.resolve_status_owner_identity(env, tmp_path) == identity
        caller = runtime_environment.CallerContext(env, tmp_path)
        assert caller_identity.resolve(caller, None)[0] == "writer"


def test_only_a_top_level_agy_shell_owns_its_conversation() -> None:
    def identity(environment: dict[str, str]) -> shared_roots.StatusFileIdentity:
        return caller_identity.status_identity("conv", {"ANTIGRAVITY_CONVERSATION_ID": "conv", **environment}, False)

    assert identity({}) == shared_roots.StatusFileIdentity("conv", "root.json", None)
    for refused in ({"AGENT_TOOLKIT_DELEGATED_SESSION": "1"}, {"AGENT_TOOLKIT_STATUS_HOST_SESSION": "other"}):
        with pytest.raises(ActionableError, match="担当の持ち主を決められません"):
            identity(refused)


@pytest.mark.parametrize("launch_kind", ["delegate", "shell", "write"])
@pytest.mark.asyncio
async def test_start_and_resume_deliver_public_wait_notice(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, launch_kind: shared_state.LaunchKind
) -> None:
    from agent_toolkit._common import host_homes  # noqa: PLC0415

    config = host_homes.claude_config_dir()
    (config / "rules").mkdir(parents=True, exist_ok=True)
    rule = config / "rules" / "environment.local.md"
    rule.write_text("この環境では操作を記録する。", encoding="utf-8")
    fake = _install_fake_agy(tmp_path, monkeypatch)
    captured = tmp_path / "prompts.jsonl"
    fake.write_text(
        _FAKE_AGY.format(python=sys.executable).replace(
            '            prompt = params["prompt"][0]["text"]\n',
            '            prompt = params["prompt"][0]["text"]\n'
            f'            with open({str(captured)!r}, "a", encoding="utf-8") as out:\n'
            '                out.write(json.dumps(system + prompt) + "\\n")\n',
        ),
        encoding="utf-8",
    )
    async with antigravity.AntigravityManager() as backend:
        session = await backend.start("起動", str(tmp_path), launch_kind=launch_kind)
        while not session.terminal:
            await asyncio.sleep(0.01)
        rule.write_text("更新した環境規範。", encoding="utf-8")
        resumed = await backend.resume(
            session.session_id, shared_state.ResumePrompt("再開"), str(tmp_path), launch_kind=launch_kind
        )
        while not resumed.terminal:
            await asyncio.sleep(0.01)
    prompts = [json.loads(line) for line in captured.read_text().splitlines()]
    assert len(prompts) == 2
    assert "この環境では操作を記録する。" in prompts[0]
    assert "更新した環境規範。" in prompts[1]
    assert "この環境では操作を記録する。" not in prompts[1]
    assert launch_prompts.PUBLIC_WAIT_NOTICE in prompts[0]
    assert "atk agents wait" in prompts[0]
    assert "`manage_task`で繰り返し確かめない" in prompts[0] and "`NotificationTimeoutSeconds`" in prompts[0]
    assert launch_prompts.auto_resume_notice() not in prompts[0]
    assert 'kind="cli-runtime"' in prompts[0]
    assert 'kind="cli-runtime"' not in prompts[1]
    assert all(f'path="{rule}"' in prompt for prompt in prompts)


@pytest.mark.asyncio
async def test_pending_child_result_is_held_and_continues_same_conversation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fake_agy(tmp_path, monkeypatch)
    async with antigravity.AntigravityManager() as backend:
        session = await backend.start("開始", str(tmp_path))
        while not session.terminal:
            await asyncio.sleep(0.01)
        session.live_child_session_ids.add("child-session")
        session.agent_message = "待機中: child-session"
        await backend.process_event(session, {"result": {"stopReason": "end_turn"}})
        assert session.awaiting_auto_resume
        assert not session.terminal
        assert session.pending_result is not None
        session.live_child_session_ids.clear()
        delivery = await backend.send_message(session, "子が完了したため継続")
        assert delivery["delivery"] == "reply_started"
        while not session.terminal:
            await asyncio.sleep(0.01)
        assert session.session_id == "conv-1"
        assert session.agent_message.endswith("子が完了したため継続")
        assert not session.awaiting_auto_resume
        session.live_child_session_ids.add("second-child")
        session.agent_message = "状態: completed\n結果: 完了"
        await backend.process_event(session, {"result": {"stopReason": "end_turn"}})
        assert not session.terminal
        assert session.awaiting_auto_resume
        assert session.live_child_session_ids == {"second-child"}
        assert session.pending_result == {"status": "completed", "agent_message": "状態: completed\n結果: 完了", "error": None}


def _message_after(*updates: tuple[str, str]) -> tuple[str, int]:
    session = shared_state.SessionState(session_id="conv-1", cwd=".", engine="agy", status="running")

    async def scenario() -> None:
        async with antigravity.AntigravityManager() as manager:
            for kind, text in updates:
                update = {"sessionUpdate": kind, "content": {"type": "text", "text": text}}
                await manager.process_event(
                    session, {"method": "session/update", "params": {"sessionId": session.session_id, "update": update}}
                )

    asyncio.run(scenario())
    return session.agent_message, session.repeated_lines._count


@pytest.mark.parametrize("boundary", ["agent_thought_chunk", "tool_call"])
def test_answer_after_a_background_completion_replaces_the_waiting_line(boundary: str) -> None:
    line = "`atk lane submit`の完了を待っている。\n"
    message, repeated = _message_after(
        ("agent_message_chunk", line),
        (boundary, "再開"),
        ("agent_message_chunk", "取り込み完了\n"),
        ("agent_message_chunk", "報告: /report.json"),
    )
    assert message == "取り込み完了\n報告: /report.json"
    assert repeated == _message_after(("agent_message_chunk", "取り込み完了\n"))[1]


@pytest.mark.parametrize("interleaved", ["usage_update", "tool_call_update"])
def test_updates_within_an_answer_keep_its_text(interleaved: str) -> None:
    message, _ = _message_after(
        ("agent_message_chunk", "状態: completed\n"), (interleaved, ""), ("agent_message_chunk", "結果: 完了")
    )
    assert message == "状態: completed\n結果: 完了"
