"""通信条件の実測と再検証は audit-records-antigravity.md「委譲先のACP切替」に記録する。  pyfltr: allow-comment"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator
from typing import Any

from agent_toolkit._agents_server.cli_turn import decode_event
from agent_toolkit._agents_server.session_errors import DelegateBackendError
from agent_toolkit._common import stream_lines
from agent_toolkit._common.diagnostic_redaction import diagnostic_excerpt
from agent_toolkit._common.next_action import ActionableError

_INVALID_PARAMS = -32602
_GEMINI_API_KEY_AUTH = "gemini-api-key"
_GOOGLE_LOGIN_AUTH = "oauth-personal"
_ALLOW_KINDS = ("allow_once", "allow_always")
_CANCELLED = {"outcome": {"outcome": "cancelled"}}


def _offered_values(option: dict[str, Any]) -> set[str]:
    """設定の選択肢（グループ分けを含む）が示す値を返す。  pyfltr: allow-comment"""
    values: set[str] = set()
    for choice in option.get("options") or ():
        if not isinstance(choice, dict):
            continue
        if isinstance(choice.get("value"), str):
            values.add(choice["value"])
        values |= _offered_values(choice)
    return values


def _permission_outcome(params: object) -> dict[str, Any]:
    """承認要求へ許可の選択肢で答える。委譲先は起動の引数で全ツールの自動承認を受けている。  pyfltr: allow-comment

    許可の選択肢が無い要求は取り消しとして答え、ツールを実行させない。
    """
    options = params.get("options") if isinstance(params, dict) else None
    for kind in _ALLOW_KINDS:
        for option in options if isinstance(options, list) else ():
            if isinstance(option, dict) and option.get("kind") == kind and isinstance(option.get("optionId"), str):
                return {"outcome": {"outcome": "selected", "optionId": option["optionId"]}}
    return _CANCELLED


class AcpRequestError(DelegateBackendError):
    def __init__(self, message: str, code: object) -> None:
        super().__init__(message)
        self.code = code


class AutoModeRejected(ActionableError, DelegateBackendError):
    """ACPが自動承認（`mode=auto`）の指定を拒否した。同じ入力では起動し直しても成立しない。  pyfltr: allow-comment"""

    def __init__(self, reason: str) -> None:
        super().__init__(
            reason,
            next_action=(
                "Antigravityがこの候補の自動承認を拒否したため、同じ入力で起動し直さない。"
                "書き込みが要る成果は下書きとして作り、書き込みの認可を持つ担当へ渡す。"
                "候補の設定（`write_model`など）の見直しは認可された手順でだけ行い、"
                "別の工程はその仕事が本来その工程に属する場合に限って使う"
            ),
        )


class AcpSession:
    def __init__(self, process: asyncio.subprocess.Process) -> None:
        assert process.stdin is not None and process.stdout is not None
        self._output = process.stdin
        self._input = stream_lines.iter_lines(process.stdout)
        self.session_id = ""
        self._next = 0
        self._cancel_sent = False
        self.turn_done = asyncio.Event()

    async def close_input(self) -> None:
        self._output.close()

    async def _send(self, message: dict[str, Any]) -> None:
        self._output.write((json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False) + "\n").encode())
        await self._output.drain()

    async def _exchange(self, method: str, params: dict[str, Any]) -> AsyncGenerator[dict[str, Any]]:
        self._next += 1
        request = self._next
        await self._send({"id": request, "method": method, "params": params})
        async for raw in self._input:
            message = decode_event(raw)
            if message is None or message.get("jsonrpc") != "2.0":
                continue
            if "method" in message:
                if "id" in message and message["method"] == "session/request_permission":
                    # pyfltr: allow-comment ACPは`session/cancel`の送信後に届いた承認要求へ`cancelled`で答えるよう定める。
                    # pyfltr: allow-comment https://agentclientprotocol.com/protocol/prompt-turn （Cancellation）
                    outcome = _CANCELLED if self._cancel_sent else _permission_outcome(message.get("params"))
                    await self._send({"id": message["id"], "result": outcome})
                elif "id" in message:
                    await self._send({"id": message["id"], "error": {"code": -32601, "message": "Unsupported client method"}})
                elif message.get("method") == "session/update":
                    yield message
                continue
            if message.get("id") == request:
                error = message.get("error")
                if isinstance(error, dict):
                    text = diagnostic_excerpt(str(error.get("message", "")), prefix_chars=600)
                    code = error.get("code")
                    raise AcpRequestError(f"Antigravity ACP {method} failed ({code}): {text}", code)
                if not isinstance(message.get("result"), dict):
                    raise DelegateBackendError(f"Antigravity ACP {method} returned no result")
                yield message
                return
        raise DelegateBackendError(f"Antigravity ACP ended before the response to {method}")

    async def _request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        async for message in self._exchange(method, params):
            if "result" in message:
                return message["result"]
        raise DelegateBackendError(f"Antigravity ACP {method} returned no result")

    async def open(
        self, cwd: str, existing: str | None, system: str, model: str | None, effort: str | None, *, api_key: bool = False
    ) -> str:
        server = await self._request("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        if server.get("protocolVersion") != 1:
            raise DelegateBackendError("Antigravity ACP does not support protocol version 1")
        methods = {item.get("id") for item in server.get("authMethods", ()) if isinstance(item, dict)}
        if api_key:
            if _GEMINI_API_KEY_AUTH not in methods:
                raise DelegateBackendError("Antigravity ACP does not offer Gemini API key authentication")
            await self._request("authenticate", {"methodId": _GEMINI_API_KEY_AUTH})
        elif _GOOGLE_LOGIN_AUTH in methods:
            # pyfltr: allow-comment ACPは保存済みのGoogleログインを自動では読み込まないことがあり、その時はsession/newを
            # pyfltr: allow-comment Authentication requiredで拒否する。この方式の認証要求で保存済みのログインを読み込ませる。
            await self._request("authenticate", {"methodId": _GOOGLE_LOGIN_AUTH})
        options: dict[str, Any] = {"cwd": cwd, "mcpServers": []}
        if existing is None:
            options["_meta"] = {"antigravity": {"systemPrompt": {"append": system}}}
            session = await self._request("session/new", options)
            identifier = session.get("sessionId")
        else:
            # pyfltr: allow-comment ACPは`loadSession`を示さないAgentへの`session/load`を禁じる（session-setupの節）。
            capabilities = server.get("agentCapabilities")
            if not isinstance(capabilities, dict) or capabilities.get("loadSession") is not True:
                raise DelegateBackendError("Antigravity ACP does not offer loadSession to continue the conversation")
            options["sessionId"] = existing
            session = await self._request("session/load", options)
            identifier = session.get("sessionId", existing)
        if not isinstance(identifier, str) or not identifier or (existing is not None and identifier != existing):
            raise DelegateBackendError("Antigravity ACP returned an unexpected sessionId")
        self.session_id = identifier
        configs = {
            item["id"]: item
            for item in session.get("configOptions", ())
            if isinstance(item, dict) and isinstance(item.get("id"), str)
        }
        values = {name: item.get("currentValue") for name, item in configs.items()}
        # pyfltr: allow-comment Auto modeは端末サンドボックスと配布状況で選択肢から消える。
        # pyfltr: allow-comment 無い時は起動の引数の自動承認に任せる。
        mode = "auto" if "auto" in _offered_values(configs.get("mode", {})) else None
        for name, value in (("model", model), ("thought_level", effort), ("mode", mode)):
            if value is not None and value != values.get(name):
                try:
                    await self._request(
                        "session/set_config_option", {"sessionId": identifier, "configId": name, "value": value}
                    )
                except AcpRequestError as error:
                    if name == "model" and error.code == _INVALID_PARAMS:
                        raise AcpRequestError("model_not_found", error.code) from error
                    if name == "mode" and error.code == _INVALID_PARAMS:
                        raise AutoModeRejected(str(error)) from error
                    raise
        return identifier

    async def prompt(self, text: str) -> AsyncGenerator[dict[str, Any]]:
        async for message in self._exchange(
            "session/prompt", {"sessionId": self.session_id, "prompt": [{"type": "text", "text": text}]}
        ):
            yield message

    async def cancel(self) -> None:
        if not self._cancel_sent:
            await self._send({"method": "session/cancel", "params": {"sessionId": self.session_id}})
            self._cancel_sent = True
