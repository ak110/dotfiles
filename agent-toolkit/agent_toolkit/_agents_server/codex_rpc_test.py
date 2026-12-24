"""Codexのrpcを検証する。"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import pathlib
import shutil
import sys
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest

from agent_toolkit._agents_server import cli_turn, codex_rpc, mcp_tools, session_errors, state
from agent_toolkit._agents_server import codex as subject
from agent_toolkit._agents_server import plugin_root as plugin_roots
from agent_toolkit._common import plugin_environment
from agent_toolkit._testing import codex_app_server_support, codex_protocol_contract
from agent_toolkit._testing.codex_backend_support import _ChunkProcess, _DisconnectedStdin, _ignore_message, _SilentProcess
from agent_toolkit._testing.isolation import restore_host_environment

# backendの内部境界を直接検証する。

pytestmark = pytest.mark.usefixtures("codex_stable_plugin_roots")


@pytest.mark.asyncio
async def test_json_rpc_write_failure_preserves_bounded_diagnostics() -> None:
    async with subject.JsonRpcProcess(_ignore_message, _ignore_message) as client:
        process = _SilentProcess()
        process.__dict__["stdin"] = _DisconnectedStdin()

        client.process = process  # type: ignore[assignment]  # ty: ignore[invalid-assignment]
        client._initialization_stage = "initialized_sent"
        client._stderr.feed("network unavailable")

        with pytest.raises(subject.AppServerError) as exc_info:
            await client.send({"method": "test"})

        message = str(exc_info.value)
        assert "peer disconnected" in message
        assert "initialized_sent" in message
        assert "child_pid" in message
        assert "network unavailable" in message


@pytest.mark.asyncio
async def test_stdout_reader_frames_response_larger_than_stream_limit_and_following_notification() -> None:
    oversized = "x" * (subject.APP_SERVER_STREAM_LIMIT_BYTES + 1)
    response = json.dumps({"id": 7, "result": {"value": oversized}}, separators=(",", ":"))
    notification = json.dumps({"method": "test/notification", "params": {"value": "received"}}, separators=(",", ":"))
    notifications: list[dict[str, Any]] = []
    received = asyncio.Event()

    async def on_notification(message: dict[str, Any]) -> None:
        notifications.append(message)
        received.set()

    async with subject.JsonRpcProcess(on_notification, _ignore_message) as client:
        client.process = _ChunkProcess(f"{response}\n{notification}\n".encode())  # type: ignore[assignment]  # ty: ignore[invalid-assignment]
        pending: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        client._pending[7] = pending
        reader = asyncio.create_task(client._read_stdout())

        result = await pending
        await received.wait()
        reader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reader

        assert result["result"]["value"] == oversized
        assert notifications == [{"method": "test/notification", "params": {"value": "received"}}]
        assert client.reader_failure is None


@pytest.mark.asyncio
async def test_close_racing_reader_failure_returns_promptly() -> None:
    """別の呼出元のcloseと読取の失敗が重なっても、closeは停止の待ち時間上限まで止まらず、失敗は1回報告される。"""
    process = _ChunkProcess(b"{not json\n")
    reported: list[BaseException] = []

    async def on_failure(error: BaseException) -> None:
        reported.append(error)

    client = subject.JsonRpcProcess(_ignore_message, _ignore_message, on_failure)
    client.process = process  # type: ignore[assignment]  # ty: ignore[invalid-assignment]
    reader = client._reader_task = asyncio.create_task(client._read_stdout())

    residual = await client.close()
    await reader
    assert client._failure_task is not None
    await client._failure_task

    assert residual == []
    assert client.closed
    assert len(reported) == 1


@pytest.mark.parametrize("shutdown_error", [False, True])
@pytest.mark.asyncio
async def test_read_failure_with_unconfirmed_shutdown_releases_requests(
    monkeypatch: pytest.MonkeyPatch, shutdown_error: bool
) -> None:
    """停止を確認できない場合も、要求の待機を解き、失敗通知と同じ理由を返す。"""
    on_failure = AsyncMock()
    client = subject.JsonRpcProcess(_ignore_message, _ignore_message, on_failure)
    pending: asyncio.Future[dict] = asyncio.get_running_loop().create_future()
    client._pending[1] = pending
    close = AsyncMock(side_effect=OSError("stop failed")) if shutdown_error else AsyncMock(return_value=["running child"])
    monkeypatch.setattr(client, "close", close)

    await client._finish_read_failure(subject.AppServerError("read failed"))
    with pytest.raises(subject.AppServerError, match="停止を確認できない対象") as failed:
        await pending
    assert on_failure.await_args is not None
    assert str(on_failure.await_args.args[0]) == str(failed.value)


@pytest.mark.parametrize("cancelled", [False, True])
@pytest.mark.asyncio
async def test_client_start_aborts_when_initialize_never_answers(monkeypatch: pytest.MonkeyPatch, cancelled: bool) -> None:
    monkeypatch.setattr(state, "SESSION_INITIALIZATION_TIMEOUT", 0.05)
    process = _SilentProcess()

    async def _spawn(*args: Any, **kwargs: Any) -> _SilentProcess:
        del args, kwargs  # noqa
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _spawn)
    async with subject.JsonRpcProcess(_ignore_message, _ignore_message) as client:
        entered = asyncio.Event()
        original_request = client.request
        initialization: dict[str, Any] = {}

        async def request(*args: Any, **kwargs: Any) -> dict[str, Any]:
            initialization.update(args[1])
            entered.set()
            return await original_request(*args, **kwargs)

        monkeypatch.setattr(client, "request", request)
        starting = asyncio.create_task(client.start())
        await entered.wait()
        if cancelled:
            starting.cancel()
        with pytest.raises(asyncio.CancelledError if cancelled else session_errors.SessionInitializationTimeoutError):
            await starting

        assert client.closed is True
        assert process.returncode == -15
        assert initialization["capabilities"].get("experimentalApi") is True


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("user_project_environment", [False, True])
async def test_codex_json_rpc_process_passes_stable_cwd(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, user_project_environment: bool
) -> None:
    observed: dict[str, Any] = {}
    plugin_venv = tmp_path / "plugin venv"
    user_bin = tmp_path / "user-bin"
    runtime_data = tmp_path / "plugin data"
    original_path = os.pathsep.join((str(plugin_venv / "bin"), str(user_bin), ""))
    monkeypatch.setenv("PATH", original_path)
    monkeypatch.setenv("VIRTUAL_ENV", str(plugin_venv))
    monkeypatch.setenv(plugin_environment.RUNTIME_ENVIRONMENT_ENV, str(plugin_venv))
    project_environment = str(tmp_path / "user-project-env") if user_project_environment else str(plugin_venv)
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", project_environment)
    monkeypatch.setenv(plugin_environment.RUNTIME_DATA_ENV, str(runtime_data))

    async def create_subprocess(*_args: Any, **kwargs: Any) -> Any:
        observed.update(kwargs)
        raise RuntimeError("capture complete")

    monkeypatch.setattr(subject.asyncio, "create_subprocess_exec", create_subprocess)
    monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    async with subject.JsonRpcProcess(
        lambda _message: asyncio.sleep(0), lambda _message: asyncio.sleep(0), root_session_id="owner-session"
    ) as client:
        with pytest.raises(RuntimeError, match="capture complete"):
            await client.start()
        environment = observed.pop("env")
        assert observed == {
            "stdin": asyncio.subprocess.PIPE,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "limit": subject.APP_SERVER_STREAM_LIMIT_BYTES,
            "cwd": codex_rpc.app_server_working_directory(),
        }
        assert environment["AGENT_TOOLKIT_OWNER_SESSION"] == "owner-session"
        assert "AGENT_TOOLKIT_DELEGATED_SESSION" not in environment
        assert environment["PATH"].split(os.pathsep) == [str(plugin_roots.SERVER_PLUGIN_ROOT / "scripts"), str(user_bin), ""]
        assert environment[plugin_environment.RUNTIME_DATA_ENV] == str(runtime_data)
        assert "VIRTUAL_ENV" not in environment
        assert plugin_environment.RUNTIME_ENVIRONMENT_ENV not in environment
        if user_project_environment:
            assert environment["UV_PROJECT_ENVIRONMENT"] == project_environment
        else:
            assert "UV_PROJECT_ENVIRONMENT" not in environment
        assert os.environ["PATH"] == original_path
        assert observed["limit"] > 64 * 1024


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_app_server_inherits_prepared_conversation_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subject.child_environment, "_INHERITED", {})
    for name in subject.mcp_environment._NON_INHERITABLE_NAMES:
        monkeypatch.setenv(name.upper(), "source-context")
    mcp_tools._prepare_child_environment()
    captured: dict[str, str] = {}

    async def spawn(*_args: Any, **kwargs: Any) -> Any:
        captured.update(kwargs["env"])
        raise RuntimeError("環境観測完了")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    async with subject.JsonRpcProcess(_ignore_message, _ignore_message, root_session_id="selected-owner") as client:
        with pytest.raises(RuntimeError, match="環境観測完了"):
            await client.start()
        forbidden = subject.mcp_environment._NON_INHERITABLE_NAMES - {
            "agent_toolkit_owner_session",
            "agent_toolkit_delegated_plugin_root",
        }
        assert not forbidden.intersection(name.casefold() for name in captured)
        assert captured["AGENT_TOOLKIT_OWNER_SESSION"] == "selected-owner"
        assert captured["AGENT_TOOLKIT_DELEGATED_PLUGIN_ROOT"] == str(plugin_roots.SERVER_PLUGIN_ROOT)


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_codex_json_rpc_request_marks_sent_before_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with subject.JsonRpcProcess(lambda _message: asyncio.sleep(0), lambda _message: asyncio.sleep(0)) as client:
        client.process = cast(Any, _SilentProcess())
        sent = asyncio.Event()

        async def send(_message: dict[str, Any]) -> None:
            return None

        monkeypatch.setattr(client, "_send", send)
        request = asyncio.create_task(client.request("turn/start", on_sent=sent.set))
        await sent.wait()

        assert not request.done()
        assert len(client._pending) == 1

        request.cancel()
        await asyncio.gather(request, return_exceptions=True)
        assert not client._pending


async def _capture_initialize_exchange(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[dict[str, Any], list[tuple[str, dict[str, Any]]]]:
    process = _SilentProcess()
    # Windowsでは、起動した子をジョブへ入れる。子は偽物なので、ジョブも偽物にする。  pyfltr: allow-comment
    transport = Mock(get_extra_info=Mock(return_value=SimpleNamespace(_handle=0)))
    monkeypatch.setattr(process, "_transport", transport, raising=False)
    monkeypatch.setattr(codex_rpc.windows_job, "WindowsJob", Mock)

    async def _spawn(*args: Any, **kwargs: Any) -> _SilentProcess:
        del args, kwargs  # noqa
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _spawn)
    captured_params: dict[str, Any] = {}
    captured_notifications: list[tuple[str, dict[str, Any]]] = []
    async with subject.JsonRpcProcess(_ignore_message, _ignore_message) as client:

        async def request(method: str, params: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
            if method == "initialize" and params is not None:
                captured_params.update(params)
                return {"userAgent": "test-codex"}
            raise AssertionError(f"予期しない要求: {method}")

        async def notify(method: str, params: dict[str, Any] | None = None) -> None:
            captured_notifications.append((method, dict(params or {})))

        monkeypatch.setattr(client, "request", request)
        monkeypatch.setattr(client, "notify", notify)
        await client.start()
    return captured_params, captured_notifications


@pytest.mark.asyncio
async def test_initialize_request_matches_recorded_codex_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    params, notifications = await _capture_initialize_exchange(monkeypatch)
    assert codex_protocol_contract.validate_initialize_params(params) == []
    assert notifications == [("initialized", {})]


@pytest.mark.asyncio
async def test_initialize_params_contract_rejects_invalid_and_drifted_schemas(monkeypatch: pytest.MonkeyPatch) -> None:
    params, _ = await _capture_initialize_exchange(monkeypatch)

    bad_type = copy.deepcopy(params)
    bad_type["capabilities"]["experimentalApi"] = "yes"
    assert codex_protocol_contract.validate_initialize_params(bad_type)

    missing_client_info = {key: value for key, value in params.items() if key != "clientInfo"}
    assert codex_protocol_contract.validate_initialize_params(missing_client_info)

    missing_version = copy.deepcopy(params)
    del missing_version["clientInfo"]["version"]
    assert codex_protocol_contract.validate_initialize_params(missing_version)

    drifted_schema = copy.deepcopy(codex_protocol_contract.INITIALIZE_PARAMS_SCHEMA)
    drifted_schema["required"] = [*drifted_schema["required"], "protocolVersion"]
    drifted_schema["properties"]["protocolVersion"] = {"type": "string"}
    assert codex_protocol_contract.validate_initialize_params(params, schema=drifted_schema)


@pytest.mark.asyncio
async def test_initialize_request_matches_installed_codex_cli_schema(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    restore_host_environment(monkeypatch)
    codex_bin = shutil.which("codex")
    if codex_bin is None:
        pytest.skip("codexコマンドが導入されていません")
    live_schema = codex_protocol_contract.generate_live_codex_initialize_schema(codex_bin, tmp_path / "codex-schema")
    assert live_schema.get("title") == "InitializeParams"
    params, _ = await _capture_initialize_exchange(monkeypatch)
    assert codex_protocol_contract.validate_initialize_params(params, schema=live_schema) == []


@pytest.mark.parametrize("owner", ["app-server", "cli-turn"])
@pytest.mark.usefixtures("own_process_tree")
@pytest.mark.asyncio
async def test_close_releases_pipes_of_an_exited_child_held_by_its_descendant(
    monkeypatch: pytest.MonkeyPatch, owner: str
) -> None:
    """子の終了後も孫が書き込み側を持ち、終端が届かない通信路を残さない。  pyfltr: allow-comment"""
    monkeypatch.setattr(asyncio, "create_subprocess_exec", codex_app_server_support.REAL_CREATE_SUBPROCESS_EXEC)
    # 孫は標準入力の終端で終わる。  pyfltr: allow-comment
    script = "import subprocess, sys; subprocess.Popen([sys.executable, '-c', 'import sys; sys.stdin.read()'])"
    pipe = asyncio.subprocess.PIPE
    process = await asyncio.create_subprocess_exec(sys.executable, "-c", script, stdin=pipe, stdout=pipe, stderr=pipe)
    transport = cast(Any, process)._transport
    try:
        await process.wait()
        assert not transport.is_closing()
        if owner == "app-server":
            client = subject.JsonRpcProcess(_ignore_message, _ignore_message)
            client.process = process
            assert await client.close() == []
        else:
            await cli_turn._terminate(process)
        assert transport.is_closing()
    finally:
        transport.close()
