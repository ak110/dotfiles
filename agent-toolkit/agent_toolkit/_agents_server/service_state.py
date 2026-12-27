from __future__ import annotations

import dataclasses
from typing import Any

from agent_toolkit._agents_server import service_types, state
from agent_toolkit._agents_server.dataclass_codec import DataclassCodec

# `row`にある値は二重に書かず、受け渡しはDBの結果で決めるため、受け渡し済みかも書かない。
# pyfltr: allow-comment(判断の理由)
_ELSEWHERE = frozenset({"last_action", "status", "turn_seq", "finalized_at", "result_delivered"})


class _StateCodec(DataclassCodec):
    def __init__(self) -> None:
        super().__init__({"resume": state.SessionResumeState})

    def _field_names(self, cls: type) -> tuple[str, ...]:
        return tuple(name for name in super()._field_names(cls) if name not in _ELSEWHERE)

    def encode(self, value: Any) -> service_types.Encoded:
        if type(value) is frozenset:
            return {"kind": "frozenset", "items": [self.encode(item) for item in value]}
        return super().encode(value)

    def decode(self, value: Any) -> Any:
        if isinstance(value, dict) and value.get("kind") == "frozenset":
            return frozenset(self.decode(item) for item in value["items"])
        if isinstance(value, dict) and value.get("kind") == "dataclass" and "context_deliveries" in value["fields"]:
            fields = value["fields"].copy()
            saved = fields.pop("context_deliveries")
            resume = super().decode({**value, "fields": fields})
            try:
                records = super().decode(saved)
            except AttributeError, KeyError, TypeError, ValueError, RecursionError:
                return resume
            if isinstance(records, tuple) and all(
                isinstance(pair, tuple) and len(pair) == 2 and all(isinstance(part, str) for part in pair) for pair in records
            ):
                return dataclasses.replace(resume, context_deliveries=records)
            return resume
        return super().decode(value)
