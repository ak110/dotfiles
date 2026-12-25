import json
import typing

from agent_toolkit._common.record_operations import codex_call, codex_result, completed_item
from agent_toolkit._common.record_rows import is_codex_event
from agent_toolkit._common.session_family import _analysis_entry


class DelegationCollector:
    def __init__(self, engine: str) -> None:
        self.engine = engine
        self._call_ids: set[str] = set()
        self._children: set[str] = set()
        self.labels: dict[str, str] = {}

    def wants(self, line: bytes) -> bool:
        return bool(self._call_ids) or b"agents_server" in line

    @property
    def children(self) -> frozenset[str]:
        return frozenset(self._children)

    def _add_result(self, value: typing.Any) -> None:
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except json.JSONDecodeError:
                return
        if not isinstance(value, dict):
            return
        structured = value.get("structuredContent")
        if isinstance(structured, dict):
            value = structured
        for key in ("session_id", "sessionId", "threadId", "conversationId"):
            child = value.get(key)
            if isinstance(child, str) and child:
                self._children.add(child)
                if isinstance(label := value.get("label"), str) and label:
                    self.labels[child] = label
                break
        excluded = value.get("excluded_candidates")
        if isinstance(excluded, list):
            for candidate in excluded:
                child = candidate.get("session_id") if isinstance(candidate, dict) else None
                if isinstance(child, str) and child:
                    self._children.add(child)

    def feed(self, record: dict[str, typing.Any]) -> None:
        record = _analysis_entry(record)
        if self.engine == "claude":
            self._feed_claude(record)
        else:
            self._feed_codex(record)

    def _feed_claude(self, record: dict[str, typing.Any]) -> None:
        message = record.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            return
        for block in content:
            if not isinstance(block, dict):
                continue
            name = block.get("name")
            if block.get("type") == "tool_use" and isinstance(name, str) and _is_start_tool(name):
                call_id = block.get("id")
                if isinstance(call_id, str):
                    self._call_ids.add(call_id)
            if block.get("type") == "tool_result" and block.get("tool_use_id") in self._call_ids:
                self._add_result(record.get("toolUseResult"))
                mcp_meta = record.get("mcpMeta")
                if isinstance(mcp_meta, dict):
                    self._add_result(mcp_meta.get("structuredContent"))
                self._call_ids.discard(block.get("tool_use_id"))

    def _feed_codex(self, record: dict[str, typing.Any]) -> None:
        payload = record.get("payload")
        if not isinstance(payload, dict):
            return
        item = completed_item(payload)
        if (
            is_codex_event(record)
            and item is not None
            and item.get("type") == "McpToolCall"
            and item.get("server") == "agents_server"
            and isinstance(item.get("tool"), str)
            and item["tool"].startswith("start")
        ):
            self._add_result(item.get("result"))
        call = codex_call(payload)
        if call is not None and call.identifier is not None and isinstance(call.name, str) and _is_start_tool(call.name):
            self._call_ids.add(call.identifier)
        result = codex_result(payload)
        if result is not None and result.call_id in self._call_ids:
            self._add_result(result.output)
            self._call_ids.discard(result.call_id)


def _is_start_tool(name: str) -> bool:
    return name.startswith("mcp__agents_server__start") or name.startswith("mcp__plugin_agent-toolkit_agents_server__start")
