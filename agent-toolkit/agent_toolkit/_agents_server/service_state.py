from __future__ import annotations

from typing import Any

# 終わった会話を後で続けるための状態を、担当のDBに保存する形と相互に変換する。  # pyfltr: allow-comment
from agent_toolkit._agents_server import service_types, state
from agent_toolkit._agents_server.dataclass_codec import DataclassCodec


class _StateCodec(DataclassCodec):
    def __init__(self) -> None:
        super().__init__({"resume": state.SessionResumeState, "registry_resume": state.RegistryResumeState})

    def _field_names(self, cls: type) -> tuple[str, ...]:
        return tuple(name for name in super()._field_names(cls) if name not in ("last_action", "context_deliveries"))

    def encode(self, value: Any) -> service_types.Encoded:
        if type(value) is frozenset:
            return {"kind": "frozenset", "items": [self.encode(item) for item in value]}
        return super().encode(value)

    def decode(self, value: Any) -> Any:
        if isinstance(value, dict) and value.get("kind") == "frozenset":
            return frozenset(self.decode(item) for item in value["items"])
        return super().decode(value)
