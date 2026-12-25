from __future__ import annotations

import contextlib
import functools
import inspect
import logging
import typing
from collections.abc import Callable, Mapping
from contextlib import AbstractAsyncContextManager
from typing import Any

import anyio
from anyio.abc import ObjectReceiveStream, ObjectSendStream
from mcp.server.context import ServerRequestContext
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from mcp.shared.message import SessionMessage
from mcp.types import (
    UNSUPPORTED_PROTOCOL_VERSION,
    CallToolRequestParams,
    CallToolResult,
    ErrorData,
    Icon,
    InputRequiredResult,
    ListToolsResult,
    PaginatedRequestParams,
    TextContent,
    ToolAnnotations,
)
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from pydantic import ValidationError

from agent_toolkit._agents_server import logging_config, tool_call_metrics
from agent_toolkit._agents_server.tool_descriptions import KIND_MCP_TOOL, schema_text
from agent_toolkit._common.diagnostic_redaction import redact_secrets
from agent_toolkit._common.next_action import ActionableError, for_error, recover_from_failure, with_next_action

_LOG = logging.getLogger("agent-toolkit.agents-server.mcp")


def _exception_result(error: BaseException) -> tool_call_metrics.Result:
    sdk_unexpected = False
    while isinstance(error, ToolError):
        sdk_unexpected |= isinstance(error, UnexpectedToolError)
        if error.__cause__ is None:
            return "unexpected_error" if sdk_unexpected else "invalid_input"
        error = error.__cause__
    if isinstance(error, PermissionError) or (
        isinstance(error, ActionableError) and isinstance(error.__cause__, PermissionError)
    ):
        return "authorization_denied"
    if isinstance(error, ValidationError) and not sdk_unexpected:
        return "invalid_input"
    if isinstance(error, anyio.get_cancelled_exc_class()):
        return "cancelled"
    return "unexpected_error"


def _unexpected_error_type(error: BaseException) -> str:
    while isinstance(error, ToolError) and error.__cause__ is not None:
        error = error.__cause__
    return type(error).__name__


def _input_error(tool: str, error: BaseException) -> tool_call_metrics.InputError:
    if tool == "未登録":
        return "unknown_tool"
    while isinstance(error, ToolError) and error.__cause__ is not None:
        error = error.__cause__
    if isinstance(error, ValidationError):
        kinds = {detail["type"] for detail in error.errors()}
        return "missing_required" if "missing" in kinds else "type_mismatch"
    return "other"


def _response_result(response: CallToolResult | InputRequiredResult) -> tool_call_metrics.Result:
    if isinstance(response, InputRequiredResult):
        return "waiting"
    return "unexpected_error" if response.is_error else "success"


def _serves_new_protocol(error: ErrorData) -> bool:
    """新方式で始まった接続は、ホストが後から試す旧方式の`initialize`を断る。ホストは新方式のまま続けられる。
    pyfltr: allow-comment(外部制約)
    """
    data = error.data
    supported = data.get("supported") if isinstance(data, Mapping) else None
    return error.code == UNSUPPORTED_PROTOCOL_VERSION and supported == list(MODERN_PROTOCOL_VERSIONS)


class _InitializationLogTracker:
    def __init__(self, connection_id: str | None = None) -> None:
        self._connection_id = connection_id
        self._pending_request_ids: set[str | int] = set()
        self._send_error: BaseException | None = None

    def reported(self, error: BaseException) -> bool:
        if isinstance(error, BaseExceptionGroup):
            return all(self.reported(child) for child in error.exceptions)
        return error is self._send_error

    def receive(self, message: SessionMessage | Exception) -> None:
        root = getattr(message, "message", None)
        if getattr(root, "method", None) == "notifications/cancelled":
            params = getattr(root, "params", None)
            identifier = params.get("requestId") if isinstance(params, dict) else None
            if type(identifier) in (str, int) and identifier in self._pending_request_ids:
                self._pending_request_ids.remove(identifier)
                _LOG.info(
                    "MCP initializeの取り消しを受信しました: request_id=%s connection_id=%s", identifier, self._connection_id
                )
            return
        if getattr(root, "method", None) != "initialize":
            return
        request_id = getattr(root, "id", None)
        if not isinstance(request_id, (str, int)):
            return
        self._pending_request_ids.add(request_id)
        _LOG.info("MCP initializeを受信しました: request_id=%s connection_id=%s", request_id, self._connection_id)

    def sent(self, message: SessionMessage) -> None:
        root = message.message
        request_id = getattr(root, "id", None)
        if request_id not in self._pending_request_ids:
            return
        self._pending_request_ids.remove(request_id)
        error = getattr(root, "error", None)
        if error is not None and _serves_new_protocol(error):
            _LOG.info(
                "MCP initializeを断りました（新方式で続ける接続のため、対処は要らない）: request_id=%s connection_id=%s",
                request_id,
                self._connection_id,
            )
            return
        if error is not None:
            _LOG.error(
                "MCP initialize応答が失敗しました: request_id=%s exception_type=%s exception=%s connection_id=%s",
                request_id,
                type(error).__name__,
                getattr(error, "message", error),
                self._connection_id,
            )
            return
        _LOG.info("MCP initialize応答が完了しました: request_id=%s connection_id=%s", request_id, self._connection_id)

    def send_failed(self, message: SessionMessage, exc: BaseException) -> None:
        root = message.message
        request_id = getattr(root, "id", None)
        if request_id not in self._pending_request_ids:
            return
        self._pending_request_ids.remove(request_id)
        self._send_error = exc
        _LOG.error(
            "MCP initialize応答の送信に失敗しました: request_id=%s exception_type=%s exception=%s connection_id=%s",
            request_id,
            type(exc).__name__,
            exc,
            self._connection_id,
        )

    def transport_closed(self) -> None:
        for request_id in sorted(self._pending_request_ids, key=str):
            _LOG.error(
                "MCP initializeが未完了のままtransportが終了しました: "
                "request_id=%s exception_type=RuntimeError exception=transport closed before initialize response "
                "connection_id=%s",
                request_id,
                self._connection_id,
            )
        self._pending_request_ids.clear()


class _ReceiveStream(typing.Protocol):
    async def receive(self) -> SessionMessage | Exception: ...
    async def aclose(self) -> None: ...


class _SendStream(typing.Protocol):
    async def send(self, item: SessionMessage) -> None: ...
    async def aclose(self) -> None: ...


class _InitializationLoggingReceiveStream(ObjectReceiveStream[SessionMessage | Exception]):
    def __init__(self, stream: _ReceiveStream, tracker: _InitializationLogTracker) -> None:
        self._stream = stream
        self._tracker = tracker

    async def receive(self) -> SessionMessage | Exception:
        try:
            message = await self._stream.receive()
        except anyio.EndOfStream:
            logging_config.record_instance_event("stdin_closed")
            raise
        self._tracker.receive(message)
        return message

    async def aclose(self) -> None:
        await self._stream.aclose()


class _InitializationLoggingSendStream(ObjectSendStream[SessionMessage]):
    def __init__(self, stream: _SendStream, tracker: _InitializationLogTracker) -> None:
        self._stream = stream
        self._tracker = tracker

    async def send(self, item: SessionMessage) -> None:
        try:
            await self._stream.send(item)
        except BaseException as exc:
            self._tracker.send_failed(item, exc)
            raise
        self._tracker.sent(item)

    async def aclose(self) -> None:
        await self._stream.aclose()


def _unexpected_error_next_action(error: Exception) -> str:
    if isinstance(error, ValueError):
        return recover_from_failure(
            component="MCPの引数処理",
            evidence="エラー本文とツールの説明",
            first_step="引数の受理形式を確認する",
            retry="書込の成否が不明な場合は再発行せず、未適用を確認してから再発行する",
        )
    return recover_from_failure(
        component="MCPの操作",
        evidence="エラー本文とMCPの状態",
        first_step="同じツールの説明で、結果を確かめる方法を読む",
        retry="書込の成否が不明な場合は再発行せず、未適用を確認してから再発行する",
    )


def _refusal(error: ActionableError | ToolError) -> CallToolResult:
    text = error.message if isinstance(error, ActionableError) else str(error)
    if "次の操作:" not in text:
        text = with_next_action(text, "ツールの説明で引数の受理形式を確かめて再発行する")
    return CallToolResult(content=[TextContent(type="text", text=text)], is_error=True)


def _actionable_tool(fn: Callable[..., Any]) -> Callable[..., Any]:

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            result = fn(*args, **kwargs)
            if inspect.isawaitable(result):
                result = await result
        except ActionableError as error:
            raise ToolError(error.message) from error
        except Exception as error:
            reason = str(error) or type(error).__name__
            raise ToolError(with_next_action(reason, for_error(error, known=_unexpected_error_next_action(error)))) from error
        return result

    return wrapper


class AgentsServerMCP(MCPServer[None]):
    def __init__(
        self,
        name: str,
        *,
        instructions: str,
        request_scope: Callable[[CallToolRequestParams], AbstractAsyncContextManager[None]] | None = None,
    ) -> None:
        super().__init__(name, instructions=instructions)
        self._agents_instructions = instructions
        self._request_scope = request_scope

    @typing.override
    def add_tool(  # noqa: PLR0913 -- 上位の署名をそのまま受け取る
        self,
        fn: Callable[..., Any],
        name: str | None = None,
        title: str | None = None,
        description: str | None = None,
        annotations: ToolAnnotations | None = None,
        icons: list[Icon] | None = None,
        meta: dict[str, Any] | None = None,
        structured_output: bool | None = None,
    ) -> None:
        resolved = description if description is not None else inspect.getdoc(fn) or ""
        super().add_tool(
            _actionable_tool(fn),
            name,
            title,
            schema_text(resolved, kind=KIND_MCP_TOOL),
            annotations,
            icons,
            meta,
            structured_output,
        )

    async def _list_registered_tools(
        self, _context: ServerRequestContext[None], _params: PaginatedRequestParams | None
    ) -> ListToolsResult:
        return ListToolsResult(tools=await self.list_tools())

    def _start_metrics(self, params: CallToolRequestParams) -> tool_call_metrics.Call | None:
        instance = logging_config.current_server_instance()
        if instance is None:
            return None
        registered = self._tool_manager.get_tool(params.name)
        tool = params.name if registered is not None else "未登録"
        accepted = registered.fn_metadata.arg_model.model_fields if registered is not None else {}
        ignored = sum(1 for key in params.arguments or {} if key not in accepted) if registered is not None else 0
        return tool_call_metrics.Call.start(instance, tool, ignored)

    async def _call_registered_tool(
        self, _context: ServerRequestContext[None] | None, params: CallToolRequestParams
    ) -> CallToolResult | InputRequiredResult:
        call = None
        with contextlib.suppress(Exception):
            call = self._start_metrics(params)
        result: tool_call_metrics.Result = "unexpected_error"
        input_error: tool_call_metrics.InputError | None = None
        exception_type: str | None = None
        try:
            try:
                async with self._request_scope(params) if self._request_scope is not None else contextlib.nullcontext():
                    response = await self.call_tool(params.name, params.arguments or {})
                    if call is not None:
                        with contextlib.suppress(Exception):
                            result = _response_result(response)
                    return response
            except BaseException as error:
                result = "unexpected_error"
                if call is not None:
                    with contextlib.suppress(Exception):
                        result = _exception_result(error)
                        if result == "invalid_input":
                            input_error = _input_error(call.tool, error)
                if result == "unexpected_error" and isinstance(error, Exception):
                    exception_type = _unexpected_error_type(error)
                    _LOG.warning(
                        "ツールの予期しない失敗: tool=%s type=%s reason=%s",
                        params.name,
                        exception_type,
                        redact_secrets(str(error) or exception_type),
                    )
                raise
        except (ActionableError, ToolError) as error:
            return _refusal(error)
        finally:
            if call is not None:
                with contextlib.suppress(Exception):
                    call.finish(result, input_error, exception_type)
