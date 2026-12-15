import asyncio
import json
import os
import pathlib
import stat
import sys
import typing
from textwrap import indent
from typing import Any

import pytest
from mcp.types import CallToolRequestParams

from agent_toolkit._agents_server import (
    antigravity,
    antigravity_acp,
    launch_prompts,
    mcp_tools,
    service_context,
    session_errors,
    shared_roots,
)
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._agents_server import state as shared_state
from agent_toolkit._common import mcp_environment, runtime_environment, session_registry, state_paths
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
            emit(id=message["id"], result={{"protocolVersion": 1}})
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
            response = "状態: completed\\n結果: " + prompt[-20:]
            update("usage_update", used=100, size=8192)
            if prompt == "中断する作業":
                update("agent_message_chunk", content={{"type": "text", "text": "途中の出力"}})
                cancel = json.loads(sys.stdin.readline())
                assert cancel["method"] == "session/cancel" and cancel["params"]["sessionId"] == conversation
                emit(id=message["id"], result={{"stopReason": "cancelled"}})
            else:
                update("agent_message_chunk", content={{"type": "text", "text": response}})
                emit(id=message["id"], result={{"stopReason": "end_turn"}})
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
        }
        assert not forbidden.intersection(name.casefold() for name in captured)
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


_WITH_AUTO = ("default", "accept-edits", "plan", "auto")
_WITHOUT_AUTO = ("default", "accept-edits", "plan")


class _FakeAcpProcess:
    def __init__(
        self,
        current_mode: str,
        mode_error: dict[str, Any] | None,
        rejected_config: str = "mode",
        offered_modes: tuple[str, ...] = _WITH_AUTO,
        permission_options: list[dict[str, Any]] | None = None,
    ) -> None:
        self.stdout = asyncio.StreamReader()
        self.stdin = self
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.replies: list[dict[str, Any]] = []
        self._current_mode = current_mode
        self._mode_error = mode_error
        self._rejected_config = rejected_config
        self._offered_modes = offered_modes
        self._permission_options = permission_options
        self._prompt_id: object = None

    def _feed(self, message: dict[str, Any]) -> None:
        self.stdout.feed_data((json.dumps(message) + "\n").encode())

    def write(self, data: bytes) -> None:
        message = json.loads(data)
        if "method" not in message:
            # pyfltr: allow-comment クライアントから委譲先への要求への応答。記録してから保留中のプロンプトを終える。
            self.replies.append(message)
            self._feed({"jsonrpc": "2.0", "id": self._prompt_id, "result": {"stopReason": "end_turn"}})
            return
        method, params = message["method"], message.get("params", {})
        if method == "session/prompt" and self._permission_options is not None:
            self.requests.append((method, params))
            self._prompt_id = message["id"]
            request = {"sessionId": params["sessionId"], "toolCall": {"toolCallId": "t1"}, "options": self._permission_options}
            self._feed({"jsonrpc": "2.0", "id": "perm-1", "method": "session/request_permission", "params": request})
            return
        self.requests.append((method, params))
        response: dict[str, Any] = {"jsonrpc": "2.0", "id": message["id"], "result": {}}
        if method == "initialize":
            response["result"] = {"protocolVersion": 1}
        elif method in {"session/new", "session/load"}:
            choices = [{"value": value, "name": value} for value in self._offered_modes]
            options = [{"id": "mode", "type": "select", "currentValue": self._current_mode, "options": choices}]
            response["result"] = {"sessionId": params.get("sessionId", "conv-1"), "configOptions": options}
        elif (
            method == "session/set_config_option"
            and params["configId"] == self._rejected_config
            and self._mode_error is not None
        ):
            response = {"jsonrpc": "2.0", "id": message["id"], "error": self._mode_error}
        self._feed(response)

    async def drain(self) -> None:
        pass

    def close(self) -> None:
        self.stdout.feed_eof()


_AUTO_MODE_REJECTION = {"code": -32602, "message": "Auto mode is not available"}


@pytest.mark.asyncio
@pytest.mark.parametrize("existing", [None, "conv-1"], ids=["new", "resume"])
@pytest.mark.parametrize(
    ("current_mode", "mode_error", "expected"),
    [
        ("auto", None, None),
        ("default", None, None),
        ("default", _AUTO_MODE_REJECTION, antigravity_acp.AutoModeRejected),
        ("default", {"code": -32603, "message": "Internal error"}, antigravity_acp.AcpRequestError),
    ],
    ids=["already-auto", "accepted", "auto-mode-rejected", "other-error"],
)
async def test_open_classifies_auto_mode_rejection(
    existing: str | None, current_mode: str, mode_error: dict[str, Any] | None, expected: type[Exception] | None
) -> None:
    process = _FakeAcpProcess(current_mode, mode_error)
    acp = antigravity_acp.AcpSession(typing.cast(asyncio.subprocess.Process, process))
    if expected is None:
        assert await acp.open(".", existing, "規範", None, None) == "conv-1"
    else:
        with pytest.raises(expected) as raised:
            await acp.open(".", existing, "規範", None, None)
        assert isinstance(raised.value, session_errors.DelegateBackendError)
        assert ("Auto mode is not available" in str(raised.value)) == (mode_error is _AUTO_MODE_REJECTION)
        is_rejection = isinstance(raised.value, antigravity_acp.AutoModeRejected)
        assert is_rejection == (expected is antigravity_acp.AutoModeRejected)
        if is_rejection:
            assert isinstance(raised.value, ActionableError)
            assert "同じ入力で起動し直さない" in raised.value.next_action
            assert "下書き" in raised.value.next_action
    mode_requests = [params for method, params in process.requests if method == "session/set_config_option"]
    assert mode_requests == ([] if current_mode == "auto" else [{"sessionId": "conv-1", "configId": "mode", "value": "auto"}])


@pytest.mark.asyncio
@pytest.mark.parametrize("existing", [None, "conv-1"], ids=["new", "resume"])
async def test_open_without_auto_mode_keeps_default_mode(existing: str | None) -> None:
    """Auto modeを選べないホストでは`mode`を設定せずに会話を開き、候補の失敗にしない。  pyfltr: allow-comment

    2026-12-15、Auto modeの無いホストでagyの委譲が`set_config_option`の拒否で毎回次の候補へ落ちていた。
    """
    process = _FakeAcpProcess("default", _AUTO_MODE_REJECTION, offered_modes=_WITHOUT_AUTO)
    acp = antigravity_acp.AcpSession(typing.cast(asyncio.subprocess.Process, process))
    assert await acp.open(".", existing, "規範", None, None) == "conv-1"
    assert [method for method, _params in process.requests if method == "session/set_config_option"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("options", "expected"),
    [
        (
            [
                {"optionId": "reject", "kind": "reject_once", "name": "Reject"},
                {"optionId": "always", "kind": "allow_always", "name": "Always"},
                {"optionId": "once", "kind": "allow_once", "name": "Allow"},
            ],
            {"outcome": "selected", "optionId": "once"},
        ),
        ([{"optionId": "always", "kind": "allow_always"}], {"outcome": "selected", "optionId": "always"}),
        ([{"optionId": "reject", "kind": "reject_once"}], {"outcome": "cancelled"}),
    ],
    ids=["allow-once", "allow-always-only", "no-allow"],
)
async def test_prompt_answers_permission_request_with_allow_option(
    options: list[dict[str, Any]], expected: dict[str, Any]
) -> None:
    """承認要求を未対応で返さず、許可の選択肢で答える（委譲先は起動の引数で全ツールを自動承認する）。  pyfltr: allow-comment"""
    process = _FakeAcpProcess("default", None, offered_modes=_WITHOUT_AUTO, permission_options=options)
    acp = antigravity_acp.AcpSession(typing.cast(asyncio.subprocess.Process, process))
    await acp.open(".", None, "規範", None, None)
    messages = [message async for message in acp.prompt("作業")]
    assert messages[-1]["result"] == {"stopReason": "end_turn"}
    assert process.replies == [{"jsonrpc": "2.0", "id": "perm-1", "result": {"outcome": expected}}]


@pytest.mark.asyncio
async def test_open_distinguishes_model_rejection_from_mode_rejection() -> None:
    process = _FakeAcpProcess("default", _AUTO_MODE_REJECTION, rejected_config="model")
    with pytest.raises(antigravity_acp.AcpRequestError) as raised:
        acp = antigravity_acp.AcpSession(typing.cast(asyncio.subprocess.Process, process))
        await acp.open(".", None, "規範", "gemini-x", None)
    assert str(raised.value) == "model_not_found"
    assert not isinstance(raised.value, antigravity_acp.AutoModeRejected)


@pytest.mark.asyncio
@pytest.mark.parametrize("offered", [True, False])
async def test_open_selects_gemini_api_key_through_acp_authentication(offered: bool) -> None:
    process = _FakeAcpProcess("auto", None)
    write = process.write

    def write_with_methods(data: bytes) -> None:
        if json.loads(data)["method"] == "initialize":
            methods = [{"id": "oauth-personal"}] + ([{"id": "gemini-api-key"}] if offered else [])
            process.requests.append(("initialize", json.loads(data)["params"]))
            response = {
                "jsonrpc": "2.0",
                "id": json.loads(data)["id"],
                "result": {"protocolVersion": 1, "authMethods": methods},
            }
            process.stdout.feed_data((json.dumps(response) + "\n").encode())
        else:
            write(data)

    process.write = write_with_methods  # type: ignore[method-assign]
    acp = antigravity_acp.AcpSession(typing.cast(asyncio.subprocess.Process, process))
    if offered:
        await acp.open(".", None, "規範", None, None, api_key=True)
        methods = [method for method, _params in process.requests]
        assert methods[:3] == ["initialize", "authenticate", "session/new"]
        assert process.requests[1][1] == {"methodId": "gemini-api-key"}
    else:
        with pytest.raises(session_errors.DelegateBackendError, match="Gemini API key"):
            await acp.open(".", None, "規範", None, None, api_key=True)
        assert [method for method, _params in process.requests] == ["initialize"]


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
            for _ in range(200):
                if session.terminal:
                    break
                await asyncio.sleep(0.02)
            await manager.close()

    asyncio.run(scenario())

    prompt = captured.read_text(encoding="utf-8")
    assert prompt.startswith(launch_prompts.launch_prompt("delegate"))
    assert launch_prompts.base_instructions() in prompt
    assert "原稿を推敲して" not in prompt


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
    assert session.engine == "agy"
    assert session.status == "completed"
    assert session.turn_seq == 2
    assert session.agent_message.endswith("続けて短くして")


def test_each_turn_records_owner_and_cli_processes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install_fake_agy(tmp_path, monkeypatch)
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / "state")
    gates = tmp_path / "executor-gates"
    gates.mkdir()
    # この試験は生存するCLIの識別を要求するため、workerでの照会と保存が終わるまで子を保持する。
    # 他の_FAKE_AGY利用試験はイベント・本文・子環境が対象で、終了後のCLI識別を要求しない。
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
        raise TimeoutError("PID登録完了の通知が届かない")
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


def test_send_message_refuses_to_replace_an_unreachable_turn() -> None:
    session = shared_state.SessionState(session_id="conv-1", cwd=".", engine="agy", status="running")

    async def scenario() -> None:
        async with antigravity.AntigravityManager() as manager:
            with pytest.raises(ValueError, match="先行turnの終了を確認できない") as raised:
                await manager.send_message(session, "続けて")
            assert isinstance(raised.value, ActionableError)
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


def _record_acp_requests(fake: pathlib.Path, log: pathlib.Path, gate: pathlib.Path) -> None:
    source = fake.read_text(encoding="utf-8")
    loop_marker = '    params = message.get("params", {})\n'
    prompt_marker = '            if prompt == "中断する作業":\n'
    assert source.count(loop_marker) == 1 and source.count(prompt_marker) == 1
    recording = (
        f"    with open({str(log)!r}, 'a', encoding='utf-8') as recorded:\n"
        "        text = params['prompt'][0]['text'] if message['method'] == 'session/prompt' else None\n"
        "        recorded.write(json.dumps([message['method'], text], ensure_ascii=False) + '\\n')\n"
    )
    long_turn = (
        '            if prompt == "長い作業":\n'
        '                update("agent_message_chunk", content={"type": "text", "text": "途中の出力"})\n'
        "                import pathlib, time\n"
        f"                while not pathlib.Path({str(gate)!r}).exists():\n"
        "                    time.sleep(0.01)\n"
        '                update("agent_message_chunk", content={"type": "text", "text": "\\n状態: completed"})\n'
        '                emit(id=message["id"], result={"stopReason": "end_turn"})\n'
        "                continue\n"
    )
    cancel_marker = "                cancel = json.loads(sys.stdin.readline())\n"
    assert source.count(cancel_marker) == 1
    cancel_recording = (
        f"                with open({str(log)!r}, 'a', encoding='utf-8') as recorded:\n"
        "                    recorded.write(json.dumps([cancel['method'], None]) + '\\n')\n"
    )
    fake.write_text(
        source.replace(loop_marker, loop_marker + recording)
        .replace(prompt_marker, long_turn + prompt_marker)
        .replace(cancel_marker, cancel_marker + cancel_recording),
        encoding="utf-8",
    )


def _requests(log: pathlib.Path) -> list[list[str | None]]:
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


@pytest.mark.asyncio
async def test_reply_to_an_interrupted_turn_preserves_the_previous_turn(tmp_path, monkeypatch):
    _install_fake_agy(tmp_path, monkeypatch)
    async with antigravity.AntigravityManager() as backend:
        session = await backend.start("中断する作業", str(tmp_path))
        async with asyncio.timeout(10):
            while not session.model_output_observed:
                await asyncio.sleep(0.01)
            await backend.interrupt(session)
            while not session.terminal:
                await asyncio.sleep(0.01)
            assert session.status == "interrupted" and session.agent_message == "途中の出力"
            result = await backend.send_message(session, "次の作業")
            assert result["delivery"] == "reply_started"
            previous = result["previous_result"]
            assert previous["status"] == "interrupted" and previous["agent_message"] == "途中の出力"
            while not session.terminal:
                await asyncio.sleep(0.01)
        assert session.turn_seq == 2 and session.session_id == "conv-1"
        assert session.agent_message.endswith("次の作業")
        assert session.context_tokens == 100 and session.context_window == 8192


@pytest.mark.asyncio
async def test_reply_to_a_running_turn_is_held_until_the_turn_ends(tmp_path, monkeypatch):
    fake = _install_fake_agy(tmp_path, monkeypatch)
    log, gate = tmp_path / "requests.jsonl", tmp_path / "finish"
    _record_acp_requests(fake, log, gate)
    retained: list[tuple[int, str, str]] = []
    async with antigravity.AntigravityManager() as backend:

        async def retain(session: shared_state.SessionState) -> None:
            retained.append((session.turn_seq, session.status, session.agent_message))

        backend.before_held_reply = retain
        session = await backend.start("長い作業", str(tmp_path))
        async with asyncio.timeout(10):
            while not session.model_output_observed:
                await asyncio.sleep(0.01)
            first = await backend.send_message(session, "追送1")
            second = await backend.send_message(session, "追送2")
            assert (first["delivery"], second["delivery"]) == ("queued", "queued")
            assert not session.terminal and session.turn_seq == 1
            gate.touch()
            while not (session.terminal and session.turn_seq == 2):
                await asyncio.sleep(0.01)
    methods = [method for method, _text in _requests(log)]
    prompts = [text for method, text in _requests(log) if method == "session/prompt"]
    assert "session/cancel" not in methods
    assert prompts == ["長い作業", "追送1\n\n追送2"]
    assert retained == [(1, "completed", "途中の出力\n状態: completed")]
    assert session.status == "completed" and session.agent_message.endswith("追送1\n\n追送2"[-20:])


@pytest.mark.asyncio
async def test_held_reply_that_cannot_start_is_reported_on_the_session(tmp_path, monkeypatch):
    fake = _install_fake_agy(tmp_path, monkeypatch)
    log, gate = tmp_path / "requests.jsonl", tmp_path / "finish"
    _record_acp_requests(fake, log, gate)
    async with antigravity.AntigravityManager() as backend:

        async def refuse(_session: shared_state.SessionState, _prompt: str) -> dict[str, Any]:
            raise RuntimeError("起動できない")

        session = await backend.start("長い作業", str(tmp_path))
        async with asyncio.timeout(10):
            while not session.model_output_observed:
                await asyncio.sleep(0.01)
            assert (await backend.send_message(session, "追送"))["delivery"] == "queued"
            monkeypatch.setattr(backend, "_send_now", refuse)
            gate.touch()
            while not (isinstance(session.error, dict) and "heldRepliesNotDelivered" in session.error):
                await asyncio.sleep(0.01)
    assert session.error["heldRepliesNotDelivered"] == 1
    assert "再送" in session.error["nextAction"]
    assert session.turn_seq == 1 and session.status == "completed"


@pytest.mark.asyncio
async def test_kill_ends_the_running_turn_and_the_held_reply_starts_next(tmp_path, monkeypatch):
    fake = _install_fake_agy(tmp_path, monkeypatch)
    log = tmp_path / "requests.jsonl"
    _record_acp_requests(fake, log, tmp_path / "unused")
    retained: list[tuple[int, str, str]] = []
    async with antigravity.AntigravityManager() as backend:

        async def retain(session: shared_state.SessionState) -> None:
            retained.append((session.turn_seq, session.status, session.agent_message))

        backend.before_held_reply = retain
        session = await backend.start("中断する作業", str(tmp_path))
        async with asyncio.timeout(10):
            while not session.model_output_observed:
                await asyncio.sleep(0.01)
            assert (await backend.send_message(session, "追送"))["delivery"] == "queued"
            await asyncio.sleep(0.2)
            assert not session.terminal
            assert "session/cancel" not in [method for method, _text in _requests(log)]
            await backend.interrupt(session)
            while not (session.terminal and session.turn_seq == 2):
                await asyncio.sleep(0.01)
    methods = [method for method, _text in _requests(log)]
    prompts = [text for method, text in _requests(log) if method == "session/prompt"]
    assert methods.count("session/cancel") == 1
    assert prompts == ["中断する作業", "追送"]
    assert retained == [(1, "interrupted", "途中の出力")]
    assert session.status == "completed" and session.agent_message.endswith("追送")


@pytest.mark.asyncio
async def test_kill_distinguishes_acp_cancel_delivery_from_terminal_result(tmp_path, monkeypatch):
    fake = _install_fake_agy(tmp_path, monkeypatch)
    signal = tmp_path / "received"
    finish = tmp_path / "finish"
    marker = '                emit(id=message["id"], result={"stopReason": "cancelled"})'
    source = fake.read_text(encoding="utf-8")
    assert source.count(marker) == 1
    fake.write_text(
        source.replace(
            marker,
            indent(
                f"import pathlib, time\n"
                f"pathlib.Path({str(signal)!r}).touch()\n"
                f"while not pathlib.Path({str(finish)!r}).exists():\n    time.sleep(0.01)\n",
                " " * 16,
            )
            + marker,
        ),
        encoding="utf-8",
    )
    async with server_manager.AgentsServerManager() as manager:
        backend = manager._backend("agy")
        session = await backend.start("中断する作業", str(tmp_path))
        async with asyncio.timeout(10):
            while not session.model_output_observed:
                await asyncio.sleep(0.01)
            with pytest.raises(TimeoutError, match="delivered but the turn did not terminate"):
                await manager.kill(session.session_id, timeout=0.3)
            while not signal.exists():
                await asyncio.sleep(0.01)
            assert not session.terminal
            assert (await manager.send_message(session.session_id, "次の作業"))["delivery"] == "queued"
            assert session.turn_seq == 1
            finish.touch()
            while not (session.terminal and session.turn_seq == 2):
                await asyncio.sleep(0.01)
        assert "次の作業" in session.agent_message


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
    assert launch_prompts.PUBLIC_WAIT_NOTICE in prompts[0]
    assert "atk agents wait" in prompts[0]
    assert launch_prompts.auto_resume_notice() not in prompts[0]
    assert 'kind="cli-runtime"' in prompts[0]
    assert 'kind="cli-runtime"' not in prompts[1]
    assert all(f'path="{rule}"' in prompt for prompt in prompts)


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
        session.agent_message = "待機中: child-session"
        await backend.process_event(session, {"result": {"stopReason": "end_turn"}})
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
        session.agent_message = "状態: completed\n結果: 完了"
        await backend.process_event(session, {"result": {"stopReason": "end_turn"}})
        assert not session.terminal
        assert session.awaiting_auto_resume
        assert session.live_child_session_ids == {"second-child"}
        assert session.pending_result == {"status": "completed", "agent_message": "状態: completed\n結果: 完了", "error": None}
