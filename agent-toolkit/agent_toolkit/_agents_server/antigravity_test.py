"""Antigravity CLI backendのコマンド構築とstream-jsonの消費を検証する。"""

import asyncio
import json
import os
import pathlib
import stat
import sys
from typing import Any

import pytest
from mcp.types import CallToolRequestParams

from agent_toolkit._agents_server import antigravity, launch_prompts, mcp_tools, service_context, session_errors, shared_roots
from agent_toolkit._agents_server import state as shared_state
from agent_toolkit._common import mcp_environment, runtime_environment, session_registry, state_paths
from agent_toolkit._common.next_action import NEXT_ACTION_PREFIX, ActionableError

_FAKE_AGY = """#!{python}
import json
import sys

args = sys.argv[1:]
assert "--settings" not in args
conversation = args[args.index("--conversation") + 1] if "--conversation" in args else "conv-1"
prompt = args[args.index("-p") + 1]
print(json.dumps({{"event": "init", "conversation_id": conversation, "init": {{"model": "gemini-3.8-flash"}}}}), flush=True)
print(json.dumps({{"event": "step_update", "step_update": {{"text_delta": "調査中"}}}}), flush=True)
response = "状態: completed\\n結果: " + prompt[-20:]
print(json.dumps({{"event": "result", "result": {{"status": "SUCCESS", "response": response}}}}), flush=True)
"""


@pytest.mark.asyncio
async def test_cli_inherits_prepared_conversation_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    for name in mcp_environment._NON_INHERITABLE_NAMES:  # pylint: disable=protected-access
        monkeypatch.setenv(name.upper(), "source-context")
    mcp_tools._prepare_child_environment()  # pylint: disable=protected-access
    captured: dict[str, str] = {}
    monkeypatch.setattr(antigravity, "_delegation_binary", lambda _environment: "agy")

    async def spawn(*_args: Any, **kwargs: Any) -> Any:
        captured.update(kwargs["env"])
        raise OSError("環境観測完了")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    async with antigravity.AntigravityManager(root_session_id="selected-owner") as backend:
        with pytest.raises(session_errors.DelegateBackendError, match="環境観測完了"):
            await backend.start("環境確認", str(tmp_path))
        forbidden = mcp_environment._NON_INHERITABLE_NAMES - {  # pylint: disable=protected-access
            "ai_agent",
            "agent_toolkit_owner_session",
            "agent_toolkit_delegated_session",
            "agent_toolkit_status_host_session",
        }
        assert not forbidden.intersection(name.casefold() for name in captured)
        assert captured["AGENT_TOOLKIT_OWNER_SESSION"] == "selected-owner"
        assert captured["AGENT_TOOLKIT_DELEGATED_SESSION"] == "1"
        assert captured["AI_AGENT"] == "1"
        assert captured["AGENT_TOOLKIT_STATUS_HOST_SESSION"] != "source-context"
        assert "ANTIGRAVITY_CONVERSATION_ID" not in captured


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


def test_build_command_passes_model_effort_and_conversation() -> None:
    command = antigravity.AntigravityManager.build_command(
        prompt="推敲して", model="gemini-3.8-flash", effort="medium", conversation_id="conv-1"
    )

    assert command[0] == "agy"
    assert command[command.index("-p") + 1] == "推敲して"
    assert command[command.index("--output-format") + 1] == "stream-json"
    assert command[command.index("--model") + 1] == "gemini-3.8-flash"
    assert command[command.index("--effort") + 1] == "medium"
    assert command[command.index("--conversation") + 1] == "conv-1"
    assert "--dangerously-skip-permissions" in command

    assert command[command.index("--print-timeout") + 1] == "3600s"


def test_build_command_omits_absent_options() -> None:
    command = antigravity.build_command("推敲して", None, None, None)

    assert "--model" not in command
    assert "--effort" not in command
    assert "--conversation" not in command


@pytest.mark.asyncio
async def test_explore_reaches_cli_on_start_and_resume(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install_fake_agy(tmp_path, monkeypatch)
    source = fake.read_text(encoding="utf-8")
    assert source.count("prompt[-20:]") == 1
    fake.write_text(source.replace("prompt[-20:]", 'prompt[-20:] + "\\n状態: completed"'), encoding="utf-8")
    async with antigravity.AntigravityManager() as backend:
        session = await backend.start("GitとPythonと読取MCPで調査", str(tmp_path), launch_kind="explore")
        async with asyncio.timeout(10):
            while not session.terminal:
                await asyncio.sleep(0.01)
        assert session.agent_message.endswith("GitとPythonと読取MCPで調査\n状態: completed")
        resumed = await backend.resume(
            session.session_id, shared_state.ResumePrompt("同じ調査を継続"), str(tmp_path), launch_kind="explore"
        )
        async with asyncio.timeout(10):
            while not resumed.terminal:
                await asyncio.sleep(0.01)
        assert resumed.session_id == session.session_id
        assert resumed.agent_message.endswith("同じ調査を継続\n状態: completed")


@pytest.mark.parametrize(
    ("payload", "expected_status"),
    [
        ({"status": "completed", "response": "整えた"}, "completed"),
        ({"status": "SUCCESS", "response": "整えた"}, "completed"),
        ({"status": "interrupted"}, "interrupted"),
        ({"status": "failed", "error": {"message": "利用上限"}}, "failed"),
        ({"status": "completed"}, "failed"),
    ],
)
def test_result_values_maps_status(payload: dict[str, Any], expected_status: str) -> None:
    """`result`イベントの状態を終了状態へ対応付け、本文の無い完了は失敗として扱う。"""
    session = shared_state.SessionState(session_id="conv-1", cwd=".", engine="agy")

    assert antigravity.result_values(session, payload)["status"] == expected_status


def test_decode_event_ignores_non_json_lines() -> None:
    assert antigravity.decode_event(b"\n") is None
    assert antigravity.decode_event(b"loading...\n") is None
    assert antigravity.decode_event(b'{"type": "init"}\n') == {"type": "init"}


def test_start_consumes_stream_and_finalizes_turn(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_agy(tmp_path, monkeypatch)

    async def scenario() -> shared_state.SessionState:
        async with antigravity.AntigravityManager() as manager:
            session = await manager.start("原稿を推敲して", str(tmp_path), "gemini-3.8-flash", "medium")
            for _ in range(200):
                if session.terminal:
                    break
                await asyncio.sleep(0.02)
            await manager.close()
            return session

    session = asyncio.run(scenario())

    assert session.session_id == "conv-1"
    assert session.engine == "agy"
    assert session.status == "completed"
    assert session.agent_message.endswith("原稿を推敲して")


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
    """通常委譲の本文先頭に、言語条件を含む委譲先の通知と起動の本文が届く。

    Antigravityはプロジェクト規範を読み込まないため、起動の本文に無いと委譲先へ言語の定めが届かない。
    言語条件の文言は原本（`agent-toolkit:delegate/references/subagent.md`「委譲を受けた担当であることの通知」）が持つため、節の到達で確かめる。
    """
    fake = _install_fake_agy(tmp_path, monkeypatch)
    captured = tmp_path / "prompt.txt"
    fake.write_text(
        _FAKE_AGY.format(python=sys.executable).replace(
            'prompt = args[args.index("-p") + 1]\n',
            f'prompt = args[args.index("-p") + 1]\nopen({str(captured)!r}, "w", encoding="utf-8").write(prompt)\n',
        ),
        encoding="utf-8",
    )

    async def scenario() -> None:
        async with antigravity.AntigravityManager() as manager:
            session = await manager.start("原稿を推敲して", str(tmp_path), "gemini-3.8-flash", "medium")
            for _ in range(200):
                if session.terminal:
                    break
                await asyncio.sleep(0.02)
            await manager.close()

    asyncio.run(scenario())

    prompt = captured.read_text(encoding="utf-8")
    assert prompt.startswith(launch_prompts.launch_prompt("delegate"))
    assert launch_prompts.base_instructions() in prompt
    assert prompt.endswith("原稿を推敲して")


def test_send_message_starts_a_new_turn_on_the_same_conversation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fake_agy(tmp_path, monkeypatch)

    async def scenario() -> tuple[dict[str, Any], shared_state.SessionState]:
        async with antigravity.AntigravityManager() as manager:
            session = await manager.start("原稿を推敲して", str(tmp_path))
            for _ in range(200):
                if session.terminal:
                    break
                await asyncio.sleep(0.02)
            delivery = await manager.send_message(session, "続けて短くして")
            for _ in range(200):
                if session.terminal:
                    break
                await asyncio.sleep(0.02)
            await manager.close()
            return delivery, session

    delivery, session = asyncio.run(scenario())

    assert delivery["delivery"] == "reply_started"
    assert session.session_id == "conv-1"
    assert session.turn_seq == 2
    assert session.agent_message.endswith("続けて短くして")


def test_each_turn_records_owner_and_cli_processes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install_fake_agy(tmp_path, monkeypatch)
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / "state")
    gates = tmp_path / "executor-gates"
    gates.mkdir()
    # この試験は生存するCLIの識別を要求するため、workerでの照会と保存が終わるまで子を保持する。
    # 他の_FAKE_AGY利用試験はイベント・本文・子環境が対象で、終了後のCLI識別を要求しない。
    marker = 'print(json.dumps({"event": "step_update"'
    waiting = f"""
import os
import pathlib
import time

gates = pathlib.Path({str(gates)!r})
(gates / (str(os.getpid()) + ".waiting")).touch()
deadline = time.monotonic() + 10
while not (gates / str(os.getpid())).exists():
    if time.monotonic() >= deadline:
        raise TimeoutError("PID登録完了の通知が届かない")
    time.sleep(0.01)
"""
    source = fake.read_text(encoding="utf-8")
    assert source.count(marker) == 1
    fake.write_text(source.replace(marker, waiting + marker), encoding="utf-8")
    original_attach = antigravity.AntigravityManager._attach_session  # pylint: disable=protected-access

    async def attach_and_release(
        manager: antigravity.AntigravityManager,
        session: shared_state.SessionState,
        process: asyncio.subprocess.Process,
        turn_seq: int,
    ) -> None:
        async def wait_for_child() -> None:
            while not (gates / f"{process.pid}.waiting").exists():
                await asyncio.sleep(0.01)

        await asyncio.wait_for(wait_for_child(), timeout=10)
        await original_attach(manager, session, process, turn_seq)
        await session.drain_registration()
        assert session.executor_process is not None and session.executor_process.pid == process.pid
        assert any(entry["pid"] == process.pid for entry in recorded())
        (gates / str(process.pid)).touch()

    monkeypatch.setattr(antigravity.AntigravityManager, "_attach_session", attach_and_release)
    owner = session_registry.owner_process()
    assert owner is not None

    def recorded() -> list[dict[str, Any]]:
        path = session_registry.registry_directory() / "conv-1.json"
        return json.loads(path.read_text(encoding="utf-8"))["processes"]

    async def scenario() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        async with antigravity.AntigravityManager(publish_registry=True) as manager:
            session = await manager.start("原稿を推敲して", str(tmp_path))
            for _ in range(200):
                if session.terminal:
                    break
                await asyncio.sleep(0.02)
            first = recorded()
            await manager.send_message(session, "続けて短くして")
            for _ in range(200):
                if session.terminal:
                    break
                await asyncio.sleep(0.02)
            await manager.close()
            return first, recorded()

    first, second = asyncio.run(scenario())

    owner_entry = owner.payload()
    assert first[0] == owner_entry and second[0] == owner_entry
    assert len(first) == len(second) == 2
    assert first[1] != second[1]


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
    assert [record["event"] for record in records] == ["init", "step_update", "result"] * 2
    assert records[2]["result"]["response"].endswith("最初の依頼")
    assert records[5]["result"]["response"].endswith("次の依頼")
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
    """イベントログの書込失敗を警告し、resultの終了処理を続ける。"""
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


def test_send_message_rejects_an_unfinished_turn() -> None:
    session = shared_state.SessionState(session_id="conv-1", cwd=".", engine="agy", status="running")

    async def scenario() -> None:
        async with antigravity.AntigravityManager() as manager:
            with pytest.raises(ValueError, match="has not finished") as raised:
                await manager.send_message(session, "続けて")
            assert isinstance(raised.value, ActionableError)
            assert f"{NEXT_ACTION_PREFIX}`atk agents wait`" in raised.value.message

    asyncio.run(scenario())


_GATED_AGY = """#!{python}
import json
import pathlib
import sys
import time

gate_dir = pathlib.Path({gate_dir!r})


def emit(payload):
    print(json.dumps(payload), flush=True)


def wait_for(name):
    while not (gate_dir / name).exists():
        time.sleep(0.01)


emit({{"event": "init", "conversation_id": "conv-1", "init": {{"model": "gemini-3.8-flash"}}}})
for step_type in ("user_input", "system_message", "error_message"):
    emit({{"event": "step_update", "step_update": {{"conversation_id": "conv-1", "state": "DONE", "step_type": step_type}}}})
wait_for("output")
emit({{"event": "step_update", "step_update": {{"conversation_id": "conv-1", "state": "DONE", "step_type": "agent_response"}}}})
wait_for("finish")
emit({{"event": "result", "result": {{"status": "SUCCESS", "response": "状態: completed\\n結果: 完了"}}}})
"""


def test_model_output_step_is_observed_and_notified(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """可用性失敗の前に届く種別は出力に数えず、本文キーの無い`agent_response`で待機側へ通知する。"""
    gate_dir = tmp_path / "gates"
    gate_dir.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "agy"
    fake.write_text(_GATED_AGY.format(python=sys.executable, gate_dir=str(gate_dir)), encoding="utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(antigravity, "_delegation_binary", lambda _env: str(fake))
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    log_directory = tmp_path / "logs"

    async def scenario() -> tuple[bool, bool]:
        condition = asyncio.Condition()
        async with antigravity.AntigravityManager(condition=condition, log_directory=log_directory) as manager:
            session = await manager.start("調査して", str(tmp_path))
            log_file = log_directory / "conv-1.jsonl"
            # 記録の追記とその行の処理は同じ同期区間で行われるため、4行目の出現は3件の`step_update`を処理し終えたことを示す。
            while not log_file.exists() or len(log_file.read_text(encoding="utf-8").splitlines()) < 4:
                await asyncio.sleep(0.01)
            before_output = session.model_output_observed
            (gate_dir / "output").touch()
            async with condition:
                await asyncio.wait_for(condition.wait_for(lambda: session.model_output_observed), timeout=10)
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


@pytest.mark.parametrize("shell_first", [False, True])
@pytest.mark.asyncio
async def test_agy_mcp_and_shell_share_service_scope(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, shell_first: bool
) -> None:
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
    params = CallToolRequestParams(name="list")
    async with service_context.ServiceManagers(state_root=tmp_path) as managers:
        first, second = (shell, mcp_env) if shell_first else (mcp_env, shell)
        with runtime_environment.bind(runtime_environment.CallerContext(first, tmp_path)):
            async with managers.scope(params) as original:
                assert original.launcher_session_id() == "conv"
        with runtime_environment.bind(runtime_environment.CallerContext(second, tmp_path)):
            async with managers.scope(params) as repeat:
                assert repeat is original
        assert list(managers.conversations) == ["writer"]


@pytest.mark.parametrize("launch_kind", ["delegate", "shell", "write"])
@pytest.mark.asyncio
async def test_start_and_resume_deliver_public_wait_notice(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, launch_kind: shared_state.LaunchKind
) -> None:
    """起動と再開へ、ホスト規範の現行本文、公開待機の指示、保持CLIの位置を配送する。

    Antigravityのイベント処理は子の起動結果を追跡集合へ登録しないため、自動再開の保証は配送しない。
    """
    from agent_toolkit._common import host_homes  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    config = host_homes.claude_config_dir()
    (config / "rules").mkdir(parents=True, exist_ok=True)
    rule = config / "rules" / "environment.local.md"
    rule.write_text("この環境では操作を記録する。", encoding="utf-8")
    fake = _install_fake_agy(tmp_path, monkeypatch)
    captured = tmp_path / "prompts.jsonl"
    fake.write_text(
        _FAKE_AGY.format(python=sys.executable).replace(
            'prompt = args[args.index("-p") + 1]\n',
            'prompt = args[args.index("-p") + 1]\n'
            f'with open({str(captured)!r}, "a", encoding="utf-8") as out:\n'
            '    out.write(json.dumps(prompt) + "\\n")\n',
        ),
        encoding="utf-8",
    )
    async with antigravity.AntigravityManager() as backend:
        session = await backend.start("起動", str(tmp_path), launch_kind=launch_kind)
        async with asyncio.timeout(10):
            while not session.terminal:
                await asyncio.sleep(0.01)
        rule.write_text("更新した環境規範。", encoding="utf-8")
        resumed = await backend.resume(
            session.session_id, shared_state.ResumePrompt("再開"), str(tmp_path), launch_kind=launch_kind
        )
        async with asyncio.timeout(10):
            while not resumed.terminal:
                await asyncio.sleep(0.01)
    prompts = [json.loads(line) for line in captured.read_text().splitlines()]
    assert len(prompts) == 2
    assert "この環境では操作を記録する。" in prompts[0]
    assert "更新した環境規範。" in prompts[1]
    assert "この環境では操作を記録する。" not in prompts[1]
    for prompt in prompts:
        assert launch_prompts.PUBLIC_WAIT_NOTICE in prompt
        assert "atk agents wait" in prompt
        assert launch_prompts.auto_resume_notice() not in prompt
        assert 'kind="auto-resume"' not in prompt
        assert 'kind="cli-runtime"' in prompt
        assert f'path="{rule}"' in prompt


@pytest.mark.asyncio
async def test_pending_child_result_is_held_and_continues_same_conversation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """孫待機の結果は公開を保留し、完了通知の継続を同じ会話へ配送できる。

    子IDを追跡集合へ直接設定し、集合が既にある場合の保留分岐だけを確かめる。Antigravityのイベント処理は
    子の起動結果を集合へ登録しないため、本試験は公開起動から自動再開へ到達する能力の根拠にならない。
    結果の回収は、起動時に案内する`atk agents wait`が担う。
    """
    _install_fake_agy(tmp_path, monkeypatch)
    async with antigravity.AntigravityManager() as backend:
        session = await backend.start("開始", str(tmp_path))
        async with asyncio.timeout(10):
            while not session.terminal:
                await asyncio.sleep(0.01)
        session.live_child_session_ids.add("child-session")
        await backend.process_event(
            session, {"event": "result", "result": {"status": "SUCCESS", "response": "待機中: child-session"}}
        )
        assert session.awaiting_auto_resume
        assert not session.terminal
        assert session.pending_result is not None
        session.live_child_session_ids.clear()
        delivery = await backend.send_message(session, "子が完了したため継続")
        assert delivery["delivery"] == "reply_started"
        async with asyncio.timeout(10):
            while not session.terminal:
                await asyncio.sleep(0.01)
        assert session.session_id == "conv-1"
        assert session.agent_message.endswith("子が完了したため継続")
        assert not session.awaiting_auto_resume
        session.live_child_session_ids.add("second-child")
        await backend.process_event(
            session, {"event": "result", "result": {"status": "SUCCESS", "response": "状態: completed\n結果: 完了"}}
        )
        assert not session.terminal
        assert session.awaiting_auto_resume
        assert session.live_child_session_ids == {"second-child"}
        assert session.pending_result == {"status": "completed", "agent_message": "状態: completed\n結果: 完了", "error": None}
