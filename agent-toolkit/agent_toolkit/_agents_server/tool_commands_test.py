from __future__ import annotations

import datetime
import json
import os
import pathlib
import uuid
from typing import Any

import pytest
from mcp.types import CallToolRequestParams, CallToolResult, TextContent

from agent_toolkit import atk
from agent_toolkit._agents_server import service_rpc, service_session_control, service_transport, shared_layout, tool_commands
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._common import delegated_session, runtime_environment, service_distribution

_TARGET = {"endpoint": "endpoint", "process": "1:1", "generation": "g1"}


def _serve(monkeypatch: pytest.MonkeyPatch, respond: Any) -> list[tuple[str, dict[str, Any], float]]:
    sent: list[tuple[str, dict[str, Any], float]] = []
    monkeypatch.setattr(GenerationRegistry, "current", lambda _self: _TARGET)
    monkeypatch.setattr(GenerationRegistry, "generations", lambda _self: {})

    def request_sync(
        target: dict[str, Any], operation: str, arguments: dict[str, Any], *, timeout: float, mark_unsent: bool
    ) -> Any:
        assert mark_unsent and target == _TARGET
        sent.append((operation, arguments, timeout))
        return respond(arguments)

    monkeypatch.setattr(tool_commands.service_rpc, "request_sync", request_sync)
    return sent


@pytest.mark.parametrize(("command", "tool"), list(tool_commands.TOOLS.items()))
def test_cli_passes_mcp_arguments_and_prints_mcp_result(
    command: str, tool: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    result = CallToolResult(content=[TextContent(type="text", text='{"status": "running"}')], structured_content={})
    sent = _serve(monkeypatch, lambda _arguments: result.model_dump(by_alias=True, exclude_none=True))
    arguments = {"session_id": "b498ad4e-08cd-40b5-991f-3498c7d702d6", "message": "続けて"}

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", command, "--arguments", json.dumps(arguments)])

    assert capsys.readouterr().out == '{"status": "running"}\n'
    operation, payload, timeout = sent[0]
    assert operation == "public_call"
    sent_params = payload["params"]
    assert sent_params["name"] == tool
    if tool == "send_message":
        assert isinstance(sent_params["arguments"].get("delivery_id"), str)
        assert {k: v for k, v in sent_params["arguments"].items() if k != "delivery_id"} == arguments
    else:
        assert sent_params["arguments"] == arguments
    assert payload["caller"]["connection_id"] is None
    root = pathlib.Path(tool_commands.__file__).resolve().parents[2]
    assert payload["caller"]["environment"][delegated_session.CALLER_PLUGIN_ROOT_ENV] == str(root)
    assert payload["caller"]["cwd"] == str(pathlib.Path.cwd())
    assert timeout == tool_commands._TIMEOUT_SECONDS


def test_cli_returns_error_status_for_rejected_tool_result(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: pathlib.Path
) -> None:
    rejected = CallToolResult(content=[TextContent(type="text", text="拒否\n次の操作: 確かめる")], is_error=True)
    _serve(monkeypatch, lambda _arguments: rejected.model_dump(by_alias=True, exclude_none=True))
    arguments = tmp_path / "kill.json"
    arguments.write_text('{"session_id": "x", "timeout": 1200}', encoding="utf-8")

    with pytest.raises(SystemExit, match="1"):
        atk.main(["agents", "kill", "--arguments-file", str(arguments)])

    assert capsys.readouterr().out == "拒否\n次の操作: 確かめる\n"


def test_cli_waits_beyond_tool_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _serve(monkeypatch, lambda _arguments: {"content": []})

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "kill", "--arguments", '{"session_id": "x", "timeout": 1200}'])

    assert sent[0][2] == 1260


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["start", "send_message"])
async def test_unsent_request_diagnostic_matches_mcp_forwarding(
    tool: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    error = service_rpc.scope_mismatch(pathlib.Path("/caller"), pathlib.Path("/owner"))

    async def request(*_args: Any, **_kwargs: Any) -> Any:
        raise error

    monkeypatch.setattr(service_session_control.service_rpc, "request", request)
    params = CallToolRequestParams(name=tool, arguments={})
    with pytest.raises(service_session_control.ActionableError) as mcp_error:
        await service_rpc.forward_tool_call(_TARGET, "public_call", params, {})

    def refuse(_arguments: dict[str, Any]) -> Any:
        raise error

    _serve(monkeypatch, refuse)
    command = next(name for name, value in tool_commands.TOOLS.items() if value == tool)
    with pytest.raises(SystemExit, match="1"):
        atk.main(["agents", command, "--arguments", "{}"])

    output = capsys.readouterr().out
    assert output == mcp_error.value.message + "\n"
    assert "mcp__agent-toolkit__reconnect_mcp" in output


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "operation", "check_delivery"),
    [
        ("send_message", "public_call", True),
        ("send_message", "owned_call", True),
        ("kill", "public_call", False),
        ("send_message", "recover_owner", False),
        ("stop", "recover_owner", False),
    ],
)
async def test_forwarded_operation_with_lost_reply_is_not_resent(
    tool: str, operation: str, check_delivery: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests = []

    async def lose(*args: Any, **_kwargs: Any) -> Any:
        requests.append(args[1])
        raise TimeoutError("応答喪失")

    monkeypatch.setattr(service_rpc, "request", lose)
    params = CallToolRequestParams(name=tool, arguments={})
    with pytest.raises(service_rpc.ActionableError) as error:
        await service_rpc.forward_tool_call(_TARGET, operation, params, {})
    action = error.value.next_action
    assert requests == [operation]
    if check_delivery:
        assert "同じIDでも別IDでも送り直さない" in action
        assert "`agent-toolkit:delegate/references/wait.md`「追送の配送が未確定の場合」" in action
        assert "`atk agents wait`で正式な終了または失敗" in action and "根拠が不足する間は保留" in action
    else:
        assert "同じ操作を再送せず、`show`で成否を確かめる" in action
        assert "追送の配送が未確定の場合" not in action and "受信側の記録" not in action
        if operation == "recover_owner":
            assert "所有元での操作の成否は未確定" in error.value.message


def test_cli_does_not_resend_when_response_is_lost(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def lose(_arguments: dict[str, Any]) -> Any:
        raise TimeoutError("管理サービスの内部操作が未確定: public_call")

    sent = _serve(monkeypatch, lose)

    with pytest.raises(SystemExit, match="1"):
        atk.main(["agents", "send-message", "--arguments", '{"session_id": "x", "message": "m"}'])

    assert len(sent) == 1
    assert "成否を確定できません" in capsys.readouterr().err


def test_cli_reports_missing_service(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(GenerationRegistry, "current", lambda _self: None)

    with pytest.raises(SystemExit, match="1"):
        atk.main(["agents", "stop", "--arguments", '{"session_id": "x"}'])

    error = capsys.readouterr().err
    assert "管理サービスが起動していない" in error
    assert "受付中の世代とそのプロセスの生存を確かめて" in error
    assert "MCPサーバーagents_serverへ接続" not in error


@pytest.mark.parametrize("command", ["start", "send-message"])
def test_cli_reports_service_that_ended_after_it_was_published(
    command: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """接続できなければ要求は届いていないため、成否が不明とは案内しない。  pyfltr: allow-comment"""
    monkeypatch.setattr(GenerationRegistry, "current", lambda _self: _TARGET | {"root": "/plugin"})
    monkeypatch.setattr(GenerationRegistry, "generations", lambda _self: {})

    with pytest.raises(SystemExit, match="1"):
        atk.main(["agents", command, "--arguments", '{"session_id": "x"}'])

    error = capsys.readouterr().err
    assert "管理サービスが起動していない" in error and "確定できません" not in error


@pytest.mark.parametrize("shared", [True, False])
def test_cli_names_why_it_chose_an_isolated_service_and_where_to_send(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: pathlib.Path, shared: bool
) -> None:
    source = tmp_path / "unpublished" / "agent-toolkit"
    runtime = tmp_path / "runtime" / "agent-toolkit"
    environment = {**os.environ, service_distribution.SCOPE_ENV: f"{service_distribution.DISTRIBUTION_SCOPE_PREFIX}{source}"}
    caller = runtime_environment.CallerContext(environment, tmp_path)
    monkeypatch.setattr(tool_commands, "_caller", lambda _environment: caller)
    base = service_distribution.normal_namespace(caller)

    def current(registry: GenerationRegistry) -> dict[str, Any] | None:
        return {"root": str(runtime)} if shared and registry.directory == base else None

    monkeypatch.setattr(GenerationRegistry, "current", current)

    with pytest.raises(SystemExit, match="1"):
        atk.main(["agents", "send-message", "--arguments", '{"session_id": "x", "message": "m"}'])

    error = capsys.readouterr().err
    assert error.startswith("管理サービスが起動していない")
    assert f"この起動部分の配布物（{source}）が公開済みの配布物と一致しない" in error
    assert (str(runtime / "scripts" / "atk") in error) is shared


@pytest.mark.parametrize("value", ['["x"]', "{", None])
def test_cli_rejects_arguments_that_are_not_json_objects(
    value: str | None, capsys: pytest.CaptureFixture[str], tmp_path: pathlib.Path
) -> None:
    source = ["--arguments-file", "relative.json"] if value is None else ["--arguments", value]
    argv = ["agents", "stop", *source]

    with pytest.raises(SystemExit, match="2"):
        atk.main(argv)

    assert "次の操作:" in capsys.readouterr().err


@pytest.mark.parametrize(("command", "tool"), list(tool_commands.TOOLS.items()))
def test_schema_shows_mcp_tool_definition(command: str, tool: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", command, "--schema"])

    definition = json.loads(capsys.readouterr().out)
    assert definition["name"] == tool
    assert definition["inputSchema"]["type"] == "object"


def _conversation_owned_by(tmp_path: pathlib.Path, pid: int) -> tuple[GenerationRegistry, dict[str, str]]:
    session_id = str(uuid.uuid4())
    status = tmp_path / "agents-server" / session_id / "root.json"
    status.parent.mkdir(parents=True)
    heartbeat = datetime.datetime.now(datetime.UTC).isoformat()
    status.write_text(json.dumps({"heartbeat_at": heartbeat, "writer_process": {"pid": pid, "create_time": 1.0}}), "utf-8")
    return GenerationRegistry(tmp_path / "services" / "agents-server"), {"CLAUDE_CODE_SESSION_ID": session_id}


def test_cli_targets_generation_writing_callers_conversation(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    registry, environment = _conversation_owned_by(tmp_path, os.getpid())
    owner = {"endpoint": "old", "process": service_transport.process_identity(os.getpid()), "generation": "g0"}
    monkeypatch.setattr(GenerationRegistry, "generations", lambda _self: {"g0": owner, "g1": _TARGET})

    assert tool_commands._conversation_generation(registry, environment) == owner


def test_cli_ignores_conversation_written_by_unknown_process(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    registry, environment = _conversation_owned_by(tmp_path, os.getpid())
    monkeypatch.setattr(GenerationRegistry, "generations", lambda _self: {"g1": _TARGET})

    assert tool_commands._conversation_generation(registry, environment) is None


def test_cli_falls_back_to_accepting_generation_when_owner_closed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    owner = {"endpoint": "old", "process": "2:2", "generation": "g0"}
    monkeypatch.setattr(tool_commands, "_conversation_generation", lambda _registry, _environment: owner)
    monkeypatch.setattr(GenerationRegistry, "current", lambda _self: _TARGET)
    targets: list[str] = []

    def request_sync(target: dict[str, Any], _operation: str, _arguments: dict[str, Any], **_options: Any) -> Any:
        targets.append(target["generation"])
        if target is owner:
            raise service_rpc.RequestNotSentError("closed")
        return CallToolResult(content=[TextContent(type="text", text="ok")]).model_dump(by_alias=True, exclude_none=True)

    monkeypatch.setattr(tool_commands.service_rpc, "request_sync", request_sync)

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "kill", "--arguments", '{"session_id": "x"}'])

    assert targets == ["g0", "g1"]
    assert capsys.readouterr().out == "ok\n"


def test_ambiguous_writer_denies_cli_send_before_service_delivery(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("AGENT_TOOLKIT_OWNER_SESSION", "old-root")
    monkeypatch.setenv("CODEX_THREAD_ID", "lane-host")
    monkeypatch.setattr(service_transport, "namespace", lambda _caller: tmp_path / "services" / "agents-server")
    sent = _serve(monkeypatch, lambda _arguments: {"content": []})
    directory = shared_layout.hosts_directory("old-root", tmp_path)
    directory.mkdir(parents=True)
    for writer in ("old-writer", "new-writer"):
        (directory / f"{writer}.json").write_text(json.dumps({"version": 1, "host_session_id": "lane-host"}), encoding="utf-8")
    with pytest.raises(SystemExit, match="^4$"):
        atk.main(["agents", "send-message", "--arguments", '{"session_id": "reviewer", "message": "続けて"}'])
    assert "書込主体を一意に解決できません" in capsys.readouterr().err
    assert not sent


def test_cli_send_message_reuses_delivery_id_after_uncertain_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_STATE_DIR", str(tmp_path))
    for name in delegated_session.CURRENT_CONVERSATION_ENVS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "3f0c9a52-6d1e-4f7a-9b2c-1a2b3c4d5e6f")
    outcomes: list[Any] = [TimeoutError("応答なし"), None, None]
    ok = CallToolResult(content=[TextContent(type="text", text='{"delivery": "steered"}')], structured_content={})

    def respond(_arguments: dict[str, Any]) -> Any:
        if isinstance(outcome := outcomes.pop(0), BaseException):
            raise outcome
        return ok.model_dump(by_alias=True, exclude_none=True)

    sent = _serve(monkeypatch, respond)
    arguments = json.dumps({"session_id": "b498ad4e-08cd-40b5-991f-3498c7d702d6", "prompt": "統合許可"})
    for expected in ("1", "0", "0"):
        with pytest.raises(SystemExit, match=expected):
            atk.main(["agents", "send-message", "--arguments", arguments])
    capsys.readouterr()
    ids = [payload["params"]["arguments"]["delivery_id"] for _operation, payload, _timeout in sent]
    assert ids[0] == ids[1]
    assert ids[2] != ids[1]
