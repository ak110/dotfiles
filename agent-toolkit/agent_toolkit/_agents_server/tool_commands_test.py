from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
import subprocess
import sys
import types
import typing
import uuid
from typing import Any

import pytest
from mcp.types import CallToolResult, TextContent

from agent_toolkit import atk
from agent_toolkit._agents_server import (
    admission,
    agent_operations,
    commands,
    input_validation,
    launch_requests,
    launch_requests_preflight,
    legacy_service,
    operation_results,
    runner_answers,
    runner_client,
    service_owner_lookup,
    service_rpc,
    service_start_requests,
    service_transport,
    session_errors,
    tool_call_metrics,
    tool_commands,
)
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._agents_server.session_errors import CandidatesQuotaExhausted, StartInputError
from agent_toolkit._atk.loop import children, launches, supervisor_records
from agent_toolkit._common import delegated_session, delivery_class, runtime_environment, state_paths
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check
from agent_toolkit._testing import legacy_registry
from agent_toolkit._testing.legacy_registry import own_as

_TARGET: Any = {"endpoint": "endpoint", "process": "1:1", "generation": "g1"}
_OWNER: Any = {"endpoint": "old", "process": "2:2", "generation": "g0"}
_SESSION = "b498ad4e-08cd-40b5-991f-3498c7d702d6"


@pytest.fixture(name="caller", autouse=True)
def _caller(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> str:
    for name in (*delegated_session.CURRENT_CONVERSATION_ENVS, "AGENT_TOOLKIT_OWNER_SESSION"):
        monkeypatch.delenv(name, raising=False)
    identifier = str(uuid.uuid4())
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", identifier)
    return identifier


def _serve(monkeypatch: pytest.MonkeyPatch, respond: Any) -> list[tuple[str, dict[str, Any], float]]:
    sent: list[tuple[str, dict[str, Any], float]] = []
    monkeypatch.setattr(legacy_service, "targets", lambda _caller, _session_id: [_TARGET])

    def request_sync(target: dict[str, Any], operation: str, arguments: dict[str, Any], *, timeout: float) -> Any:
        assert target == _TARGET
        sent.append((operation, arguments, timeout))
        return respond(arguments)

    monkeypatch.setattr(service_rpc, "request_sync", request_sync)
    return sent


def _response(value: dict[str, Any]) -> dict[str, Any]:
    result = CallToolResult(content=[TextContent(type="text", text=json.dumps(value))], structured_content=value)
    return result.model_dump(by_alias=True, exclude_none=True)


def _run(command: str, arguments: dict[str, Any]) -> int | str | None:
    with pytest.raises(SystemExit) as ended:
        atk.main(["agents", command, "--arguments", json.dumps(arguments)])
    return ended.value.code


@pytest.mark.parametrize(
    ("command", "arguments"),
    [("send-message", {"prompt": "続けて"}), ("kill", {}), ("stop", {})],
)
def test_operations_on_old_agents_reach_the_old_service(
    command: str,
    arguments: dict[str, Any],
    caller: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sent = _serve(monkeypatch, lambda _arguments: _response({"status": "running"}))

    assert _run(command, {"session_id": _SESSION, **arguments}) == 0

    assert json.loads(capsys.readouterr().out)["status"] == "running" or command == "stop"
    [(operation, payload, timeout)] = sent
    assert operation == "public_call"
    assert payload["params"]["name"] == tool_commands.TOOLS[command]
    assert payload["params"]["arguments"].items() >= {"session_id": _SESSION, **arguments}.items()
    assert payload["caller"]["connection_id"] is None
    assert payload["caller"]["cwd"] == str(pathlib.Path.cwd())
    environment = payload["caller"]["environment"]
    assert environment["CLAUDE_CODE_SESSION_ID"] == caller
    root = pathlib.Path(tool_commands.__file__).resolve().parents[2]
    assert environment[delegated_session.CALLER_PLUGIN_ROOT_ENV] == str(root)
    assert timeout == legacy_service.RESPONSE_SECONDS


def test_cli_returns_error_status_for_rejected_tool_result(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: pathlib.Path
) -> None:
    rejected = CallToolResult(content=[TextContent(type="text", text="拒否\n次の操作: 確かめる")], is_error=True)
    sent = _serve(monkeypatch, lambda _arguments: rejected.model_dump(by_alias=True, exclude_none=True))
    arguments = tmp_path / "kill.json"
    arguments.write_text(json.dumps({"session_id": _SESSION, "timeout": 1200}), encoding="utf-8-sig")

    with pytest.raises(SystemExit, match="1"):
        atk.main(["agents", "kill", "--arguments-file", str(arguments)])

    printed = capsys.readouterr()
    assert "拒否\n次の操作: 確かめる" in printed.err and not printed.out
    assert sent[0][2] == 1260, "操作の待ち時間より先に応答を諦めない"


@pytest.mark.parametrize(("command", "extra"), [("send-message", {"prompt": "m"}), ("kill", {})])
def test_unsent_operation_is_reported_as_not_executed(
    command: str, extra: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def refuse(_arguments: dict[str, Any]) -> Any:
        raise service_rpc.RequestNotSentError("closed")

    _serve(monkeypatch, refuse)
    assert _run(command, {"session_id": _SESSION, **extra}) == 1
    expected = delivery_class.RESENDABLE if command == "send-message" else None
    assert delivery_class.parse(capsys.readouterr().err) == expected


def test_cli_does_not_resend_when_response_is_lost(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def lose(_arguments: dict[str, Any]) -> Any:
        raise TimeoutError("管理サービスの内部操作が未確定: public_call")

    sent = _serve(monkeypatch, lose)

    assert _run("send-message", {"session_id": _SESSION, "prompt": "m"}) == 1

    assert len(sent) == 1
    output = capsys.readouterr().err
    assert "成否を確定できません" in output and "同じ配送ID" in output


@pytest.mark.parametrize("command", ["send-message", "kill", "stop"])
@pytest.mark.parametrize("registered", [True, False])
def test_an_agent_without_its_old_service_is_refused_with_the_next_step(
    command: str, registered: bool, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(legacy_service, "targets", lambda _caller, _session_id: [])
    if registered:
        legacy_registry.publish(
            _SESSION,
            state=legacy_registry.PublicationState.PENDING_RUNNING,
            engine="claude",
            cwd="/work",
            turn_seq=1,
            launcher_session_id="another",
            owner_root_session_id="another",
        )
    extra = {"prompt": "m"} if command == "send-message" else {}
    assert _run(command, {"session_id": _SESSION, **extra}) == 1
    output = capsys.readouterr().err
    assert "次の操作: " in output
    assert ("管理サービスが動いていない" in output) is registered
    if command == "send-message":
        assert delivery_class.parse(output) == delivery_class.REJECTED


@pytest.mark.parametrize("value", ['["x"]', "{", None])
def test_cli_rejects_arguments_that_are_not_json_objects(
    value: str | None, capsys: pytest.CaptureFixture[str], tmp_path: pathlib.Path
) -> None:
    source = ["--arguments-file", "relative.json"] if value is None else ["--arguments", value]
    argv = ["agents", "stop", *source]

    with pytest.raises(SystemExit, match="2"):
        atk.main(argv)

    assert "次の操作:" in capsys.readouterr().err


def _register(monkeypatch: pytest.MonkeyPatch, *, alive: set[str], current: Any) -> None:
    own_as(monkeypatch, "owner")
    legacy_registry.publish(
        _SESSION,
        state=legacy_registry.PublicationState.PENDING_RUNNING,
        engine="claude",
        cwd="/work",
        turn_seq=1,
    )
    monkeypatch.setattr(service_owner_lookup, "lookup", lambda _area, instance: _OWNER if instance == "owner" else None)
    monkeypatch.setattr(GenerationRegistry, "current", lambda _self: current)
    monkeypatch.setattr(service_transport, "process_alive", lambda process: process in alive)


@pytest.mark.parametrize(
    ("alive", "current", "expected"),
    [
        ({"1:1", "2:2"}, _TARGET, [_OWNER, _TARGET]),
        ({"1:1"}, _TARGET, [_TARGET]),
        ({"2:2"}, _TARGET, [_OWNER]),
        ({"2:2"}, _OWNER, [_OWNER]),
        ({"2:2"}, None, [_OWNER]),
        (set(), _TARGET, []),
    ],
    ids=["both", "owner-ended", "acceptor-ended", "same", "no-acceptor", "none"],
)
def test_the_service_holding_the_agent_is_asked_first(
    alive: set[str], current: Any, expected: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _register(monkeypatch, alive=alive, current=current)
    caller = runtime_environment.CallerContext(dict(os.environ), pathlib.Path.cwd())
    assert legacy_service.targets(caller, _SESSION) == expected


def test_a_closed_owner_falls_back_to_the_accepting_service(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _register(monkeypatch, alive={"1:1", "2:2"}, current=_TARGET)
    asked: list[str] = []

    def request_sync(target: dict[str, Any], _operation: str, _arguments: dict[str, Any], *, timeout: float) -> Any:
        del timeout
        asked.append(target["generation"])
        if target is _OWNER:
            raise service_rpc.RequestNotSentError("closed")
        return _response({"status": "interrupted"})

    monkeypatch.setattr(service_rpc, "request_sync", request_sync)
    assert _run("kill", {"session_id": _SESSION}) == 0
    assert asked == ["g0", "g1"]
    assert json.loads(capsys.readouterr().out) == {"status": "interrupted"}


def test_a_service_that_cannot_be_reached_is_reported_as_not_sent(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(legacy_service, "targets", lambda _caller, _session_id: [{**_TARGET, "endpoint": "missing"}])
    assert _run("send-message", {"session_id": _SESSION, "prompt": "m"}) == 1
    output = capsys.readouterr().err
    assert "未配送" in output and "確定できません" not in output


def test_cli_send_message_reuses_delivery_id_after_uncertain_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    outcomes: list[Any] = [TimeoutError("応答なし"), None, None]

    def respond(_arguments: dict[str, Any]) -> Any:
        if isinstance(outcome := outcomes.pop(0), BaseException):
            raise outcome
        return _response({"delivery": "steered"})

    sent = _serve(monkeypatch, respond)
    for expected in (1, 0, 0):
        assert _run("send-message", {"session_id": _SESSION, "prompt": "統合許可"}) == expected
    ids = [payload["params"]["arguments"]["delivery_id"] for _operation, payload, _timeout in sent]
    assert ids[0] == ids[1]
    assert ids[2] != ids[1]


@pytest.mark.parametrize("command", ["send-message", "kill", "stop"])
def test_a_wrong_target_is_refused_without_a_failure_log(command: str, capfd: pytest.CaptureFixture[str]) -> None:
    unknown = f"a2-{uuid.uuid4()}"
    assert _run(command, {"session_id": unknown, **({"prompt": "続けて"} if command == "send-message" else {})}) == 1
    printed = capfd.readouterr()
    assert (printed.out + printed.err).count(f"unknown session: {unknown}") == 1
    log = state_paths.state_dir() / "agents-server.log"
    assert not log.exists() or "予期しない失敗" not in log.read_text(encoding="utf-8")


def test_unexpected_failure_is_logged_but_not_repeated_on_the_terminal(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    async def fail(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("想定外の故障")

    monkeypatch.setattr(runner_client, "call", fail)
    assert _run("kill", {"session_id": f"a2-{uuid.uuid4()}"}) == 1
    printed = capfd.readouterr()
    assert (printed.out + printed.err).count("想定外の故障") == 1
    log = (state_paths.state_dir() / "agents-server.log").read_text(encoding="utf-8")
    assert "担当の操作の予期しない失敗: operation=kill" in log


def _worker_refusal(case: str) -> ActionableError:
    if case in ("answered_quota", "answered_mixed"):
        quota = case == "answered_quota"
        cls = CandidatesQuotaExhausted if quota else session_errors.ActionableRuntimeError
        reasons = [{"reason": "利用枠"}] if quota else [{"reason": "利用枠"}, {"reason": "認証障害"}]
        error = cls(f"候補なし: {reasons}", next_action="確認する")
        session_errors.attach_start_failure(error, "quota_exhausted" if quota else "unavailable", reasons)
        return error
    if case == "answered_cwd":
        with pytest.raises(ActionableError) as raised:
            launch_requests_preflight.require_working_directory("/missing/directory")
        return raised.value
    if case == "answered_authority":
        return ActionableError(Check.AUTHORITY.explain("枠の外の候補"), next_action="枠の中の候補を選ぶ")
    return ActionableError("担当のプロセスが止まった", next_action="状態を確かめる")


@pytest.mark.parametrize(
    ("case", "result"),
    [
        ("full", "full"),
        ("quota", "quota_exhausted"),
        ("answered_quota", "quota_exhausted"),
        ("answered_mixed", "unexpected_error"),
        ("input", "invalid_input"),
        ("role", "invalid_input"),
        ("prompt", "invalid_input"),
        ("answered_cwd", "invalid_input"),
        ("answered_authority", "authorization_denied"),
        ("answered_stop", "unexpected_error"),
        ("crash", "unexpected_error"),
    ],
)
def test_refusals_are_recorded_and_only_unexpected_failures_are_logged(
    monkeypatch: pytest.MonkeyPatch, case: str, result: str
) -> None:
    async def refuse(_name: str, _arguments: Any) -> dict[str, Any]:
        if case == "full":
            raise admission.Full(admission.Block("満員"))
        if case == "quota":
            raise CandidatesQuotaExhausted("候補がない", next_action="待つ")
        if case == "input":
            raise StartInputError("入力がない", next_action="入力を渡す")
        if case == "role":
            launch_requests.resolve_task_document_path("general")
        if case == "prompt":
            input_validation.validate_prompt(" ")
        if case.startswith("answered_"):
            raise runner_client._raised(runner_answers.error_payload(_worker_refusal(case)))
        raise RuntimeError("想定外")

    monkeypatch.setattr(agent_operations, "call", refuse)
    assert _run("start", {"prompt": "調べる"}) == 1

    log = state_paths.state_dir() / "agents-server.log"
    warned = log.exists() and "予期しない失敗" in log.read_text(encoding="utf-8")
    assert warned == (result == "unexpected_error")
    rows = (state_paths.state_dir() / tool_call_metrics.FILE_NAME).read_text(encoding="utf-8").splitlines()
    start_row, end_row = map(json.loads, rows)
    assert end_row["result"] == result
    assert start_row["transport"] == end_row["transport"] == "cli"
    assert start_row["call_id"] == end_row["call_id"]


@pytest.mark.parametrize(
    ("argv", "name"),
    [
        (["start", "--role", "exec-review", "--param", "WI記録=a.md\udce3b.md"], "--param WI記録"),
        (["start", "--role", "explore", "調べる\udce3"], "prompt"),
        (["send-message", _SESSION, "続けて\udce3"], "prompt"),
        (["start-submit", "--label", "a\udce3", str(uuid.uuid4()), "調べる"], "--label"),
        (["start", "--arguments", r'{"prompt": "\udce3"}'], "prompt"),
        (["notify", "進捗\udce3"], "message"),
        (["effort", "up", "a2-\udce3"], "session_id"),
        (["show", "a2-\udce3"], "session_id"),
        (["logs", "a2-\udce3"], "session_id"),
        (["logs", "--project-dir", "/tmp/\udce3"], "project_dir"),
        (["wait", "a2-\udce3"], "session_id"),
    ],
)
def test_undecodable_values_are_refused_before_the_operation(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    name: str,
) -> None:
    def unexpected(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("読めない値のまま操作へ進んだ")

    monkeypatch.setattr(tool_commands, "_perform", unexpected)
    monkeypatch.setattr(commands, "send_notification", unexpected)
    with pytest.raises(SystemExit, match="2"):
        atk.main(["agents", *argv])
    error = capsys.readouterr().err
    assert name in error and "UTF-8として読めない" in error
    assert "証拠" not in error and "不具合" not in error
    assert not caplog.records


@pytest.mark.parametrize("command", ["start", "send-message"])
@pytest.mark.parametrize("option", ["--prompt-file", "--body-file"])
def test_body_file_options_deliver_the_same_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, command: str, option: str
) -> None:
    body = tmp_path / "body.md"
    body.write_text("続きを頼む\n", encoding="utf-8")
    received: list[Any] = []

    async def perform(request: Any, _environment: Any) -> Any:
        received.append(request.arguments["prompt"])
        return types.SimpleNamespace(result="success", text="", is_error=False)

    monkeypatch.setattr(tool_commands, "_perform", perform)
    target = [_SESSION] if command == "send-message" else ["--role", "exec"]
    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", command, *target, option, str(body)])
    assert received == ["続きを頼む\n"]


def test_supervisor_reads_the_full_refusal_the_command_prints(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    refusal = operation_results.OperationResult(
        {session_errors.START_NOT_CREATED_NEXT_ACTION_KEY: "空きを待つ"}, "同時に動く担当の上限に達した"
    )
    response = service_start_requests._Full(refusal).response(launches.request_id("supervisor", "key"))

    async def refuse(*_args: object) -> operation_results.OperationResult:
        return response

    def run(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), pytest.raises(SystemExit) as ended:
            print("警告: 別の行", file=sys.stderr)
            atk.main(args)
        return subprocess.CompletedProcess(args, int(ended.value.code or 0), out.getvalue(), err.getvalue())

    monkeypatch.setattr(tool_commands, "_perform", refuse)
    monkeypatch.setattr(children, "atk", run)
    arguments = typing.cast("supervisor_records.LaunchArguments", {})
    for _attempt in range(2):
        assert launches.ensure("supervisor", "key", lambda _replaced: arguments, tmp_path).state == "full"
