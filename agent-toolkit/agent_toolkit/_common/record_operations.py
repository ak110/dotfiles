"""会話の記録のツールの呼び出し・結果・完了した項目・利用量を、エンジンによらない型で読む。
Codexの種類の名前を読む処理ごとに持つと、形が変わった時に一部だけが古いまま残る。 pyfltr: allow-comment(判断の理由)
"""

import json
import typing
from collections.abc import Mapping

type Entry = dict[str, typing.Any]

_JSON_CALL = "function_call"
_CALLS = frozenset({_JSON_CALL, "custom_tool_call"})
_OUTPUTS = frozenset({"function_call_output", "custom_tool_call_output"})
_HOSTED_CALLS = frozenset({"local_shell_call", "web_search_call"})
_COMPLETED = "item_completed"
_USAGE = "token_count"


class ToolCall(typing.NamedTuple):
    call_id: typing.Any
    name: typing.Any
    input: typing.Any
    recorded: Entry
    encoded: bool = False

    @property
    def identifier(self) -> str | None:
        return self.call_id if isinstance(self.call_id, str) else None

    @property
    def decoded_input(self) -> typing.Any:
        if not self.encoded or not isinstance(self.input, str):
            return self.input
        try:
            return json.loads(self.input)
        except ValueError:
            return self.input


class ToolResult(typing.NamedTuple):
    call_id: typing.Any
    output: typing.Any
    is_error: typing.Any = None

    @property
    def identifier(self) -> str | None:
        return self.call_id if isinstance(self.call_id, str) else None


class TokenCount(typing.NamedTuple):
    recorded: bool
    last: typing.Any
    total: typing.Any
    rate_limits: typing.Any


def codex_call(payload: object) -> ToolCall | None:
    if not isinstance(payload, dict) or payload.get("type") not in _CALLS:
        return None
    return ToolCall(
        payload.get("call_id"),
        payload.get("name"),
        payload.get("arguments", payload.get("input")),
        payload,
        payload["type"] == _JSON_CALL,
    )


def uses_codex_tool(payload: object) -> bool:
    return codex_call(payload) is not None or (isinstance(payload, dict) and payload.get("type") in _HOSTED_CALLS)


def codex_result(payload: object) -> ToolResult | None:
    if not isinstance(payload, dict) or payload.get("type") not in _OUTPUTS:
        return None
    return ToolResult(payload.get("call_id"), payload.get("output"))


def _blocks(entry: Mapping[str, typing.Any], kind: str) -> list[Entry]:
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return []
    return [block for block in content if isinstance(block, dict) and block.get("type") == kind]


def tool_calls(entry: Mapping[str, typing.Any]) -> list[ToolCall]:
    calls = [ToolCall(block.get("id"), block.get("name"), block.get("input"), block) for block in _blocks(entry, "tool_use")]
    call = codex_call(entry.get("payload"))
    return calls if call is None else [*calls, call]


def tool_results(entry: Mapping[str, typing.Any]) -> list[ToolResult]:
    results = [
        ToolResult(block.get("tool_use_id"), block.get("content"), block.get("is_error"))
        for block in _blocks(entry, "tool_result")
    ]
    result = codex_result(entry.get("payload"))
    return results if result is None else [*results, result]


def completed_item(event: object) -> Entry | None:
    if not isinstance(event, dict) or event.get("type") != _COMPLETED:
        return None
    item = event.get("item")
    return item if isinstance(item, dict) else None


def may_be_completed_item(line: str) -> bool:
    return f'"{_COMPLETED}"' in line


def token_count(event: object) -> TokenCount | None:
    if not isinstance(event, dict) or event.get("type") != _USAGE:
        return None
    recorded = event.get("info")
    info = recorded if isinstance(recorded, dict) else {}
    return TokenCount(
        isinstance(recorded, dict), info.get("last_token_usage"), info.get("total_token_usage"), event.get("rate_limits")
    )


def may_be_token_count(line: bytes) -> bool:
    return f'"{_USAGE}"'.encode() in line
