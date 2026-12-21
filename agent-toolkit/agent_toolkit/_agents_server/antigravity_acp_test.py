import asyncio
import json
import typing
from typing import Any

import pytest

from agent_toolkit._agents_server import (
    antigravity_acp,
    session_errors,
)
from agent_toolkit._common.next_action import ActionableError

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
            response["result"] = {"protocolVersion": 1, "agentCapabilities": {"loadSession": True}}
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
async def test_prompt_cancels_permission_request_after_cancel() -> None:
    """`session/cancel`の送信後に届いた承認要求は、許可の選択肢があっても`cancelled`で答える。  pyfltr: allow-comment"""
    options = [{"optionId": "once", "kind": "allow_once", "name": "Allow"}]
    process = _FakeAcpProcess("default", None, offered_modes=_WITHOUT_AUTO, permission_options=options)
    write = process.write

    def write_without_cancel_reply(data: bytes) -> None:
        message = json.loads(data)
        if message.get("method") == "session/cancel":
            process.requests.append((message["method"], message["params"]))
            return
        write(data)

    process.write = write_without_cancel_reply  # type: ignore[method-assign]
    acp = antigravity_acp.AcpSession(typing.cast(asyncio.subprocess.Process, process))
    await acp.open(".", None, "規範", None, None)
    await acp.cancel()
    messages = [message async for message in acp.prompt("作業")]
    assert messages[-1]["result"] == {"stopReason": "end_turn"}
    assert ("session/cancel", {"sessionId": "conv-1"}) in process.requests
    assert process.replies == [{"jsonrpc": "2.0", "id": "perm-1", "result": {"outcome": {"outcome": "cancelled"}}}]


@pytest.mark.asyncio
async def test_open_does_not_load_without_load_session_capability() -> None:
    """`loadSession`を示さないAgentへ`session/load`を送らない。  pyfltr: allow-comment"""
    process = _FakeAcpProcess("auto", None)
    _offer_auth_methods(process, [], load_session=False)
    acp = antigravity_acp.AcpSession(typing.cast(asyncio.subprocess.Process, process))
    with pytest.raises(session_errors.DelegateBackendError, match="loadSession"):
        await acp.open(".", "conv-1", "規範", None, None)
    assert [method for method, _params in process.requests] == ["initialize"]


@pytest.mark.asyncio
async def test_open_distinguishes_model_rejection_from_mode_rejection() -> None:
    process = _FakeAcpProcess("default", _AUTO_MODE_REJECTION, rejected_config="model")
    with pytest.raises(antigravity_acp.AcpRequestError) as raised:
        acp = antigravity_acp.AcpSession(typing.cast(asyncio.subprocess.Process, process))
        await acp.open(".", None, "規範", "gemini-x", None)
    assert str(raised.value) == "model_not_found"
    assert not isinstance(raised.value, antigravity_acp.AutoModeRejected)


def _offer_auth_methods(process: _FakeAcpProcess, methods: list[str], *, load_session: bool = True) -> None:
    """偽のACPの`initialize`に、指定した認証方式を示させる。  pyfltr: allow-comment"""
    write = process.write

    def write_with_methods(data: bytes) -> None:
        message = json.loads(data)
        if message["method"] != "initialize":
            write(data)
            return
        process.requests.append(("initialize", message["params"]))
        result = {
            "protocolVersion": 1,
            "agentCapabilities": {"loadSession": load_session},
            "authMethods": [{"id": method} for method in methods],
        }
        process.stdout.feed_data((json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}) + "\n").encode())

    process.write = write_with_methods  # type: ignore[method-assign]


@pytest.mark.asyncio
@pytest.mark.parametrize("offered", [True, False])
async def test_open_selects_gemini_api_key_through_acp_authentication(offered: bool) -> None:
    process = _FakeAcpProcess("auto", None)
    _offer_auth_methods(process, ["oauth-personal"] + (["gemini-api-key"] if offered else []))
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


@pytest.mark.asyncio
@pytest.mark.parametrize("existing", [None, "conv-1"], ids=["new", "resume"])
@pytest.mark.parametrize("offered", [True, False])
async def test_open_signs_in_with_stored_google_login_for_subscription(existing: str | None, offered: bool) -> None:
    """サブスクリプションの接続は、会話を開く前にGoogleログインの方式で認証する。  pyfltr: allow-comment

    agy 1.5.31のACPは、この認証要求が無いと保存済みのログインがあってもsession/newを
    `Authentication required`（-32000）で拒否した（2026-12-16、euryale）。
    """
    process = _FakeAcpProcess("auto", None)
    _offer_auth_methods(process, (["oauth-personal"] if offered else []) + ["gemini-api-key"])
    acp = antigravity_acp.AcpSession(typing.cast(asyncio.subprocess.Process, process))
    await acp.open(".", existing, "規範", None, None)
    opened = "session/new" if existing is None else "session/load"
    if offered:
        assert [method for method, _params in process.requests] == ["initialize", "authenticate", opened]
        assert process.requests[1][1] == {"methodId": "oauth-personal"}
    else:
        assert [method for method, _params in process.requests] == ["initialize", opened]
