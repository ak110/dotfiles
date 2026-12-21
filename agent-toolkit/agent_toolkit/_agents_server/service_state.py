from __future__ import annotations

# 明示した状態型だけを往復し、SessionStateの保存taskを含む内部状態も検収する。
import dataclasses
import enum
import functools
import json
from typing import Any

import pydantic

from agent_toolkit._agents_server import load_breakdown, service_types, state, turn_state
from agent_toolkit._agents_server.service_resources import DataclassCodec
from agent_toolkit._common import claude_usage_limit, payg_spending, session_registry

_NON_WIRE_FIELDS = {
    "turn_control_lock",
    "_registration_task",
    "_registration_lock",
    "_active_item",
    "_effort_resume",
    "_overload_retry",
    "_usage_limit_retry",
    "claude_payg_check_at",
    "start_request",
    "unstarted_switch_excluded",
    "context_deliveries",
    "codex_start_requested",
    "codex_reply_reconciled",
    "codex_reply_completion_scheduled",
    "codex_reply_start",
}
# 撤去した欄。旧世代からの移譲で届くため、受信側で読み捨てる（2026-12-01）。 pyfltr: allow-comment
# 2026-12-08に戻した自動リセットは、確認中の状態を利用上限の保留だけで持ち、この欄を使わない。 pyfltr: allow-comment
_RETIRED_FIELDS = frozenset({"codex_auto_reset_pending"})
# pydanticの検証を通して往復させる型。従量課金の仮計上は移譲先が同じ予約を精算するため保存する。 pyfltr: allow-comment
VALIDATED_TYPES: dict[str, type] = {"payg_turn": payg_spending.Turn}
_STATE_PROJECTIONS = (
    "current_item",
    "current_item_started_at",
    "effort_resume_turn",
    "effort_resuming",
    "overload_resume_count",
    "overload_first_at",
    "usage_limit_wait_count",
    "usage_limit_first_at",
)


class UnsupportedStateEnum(TypeError):
    def __init__(self, enum_type: type[enum.Enum]) -> None:
        super().__init__("未対応のsession状態enum")
        self.enum_type = enum_type


class _StateCodec(DataclassCodec):
    def __init__(self) -> None:
        super().__init__(
            {
                "resume": state.SessionResumeState,
                "registry_resume": state.RegistryResumeState,
                "live_task": state.LiveTask,
                "background": turn_state.BackgroundWait,
                "overload": turn_state.OverloadWait,
                "usage": turn_state.UsageLimitWait,
                "claude_connection": turn_state.ClaudeConnectionWait,
                "codex_provider": turn_state.CodexProviderWait,
                "result_contract": turn_state.ResultContractWait,
                "interrupted": turn_state.InterruptedWait,
                "usage_limit": claude_usage_limit.UsageLimitState,
                "process": session_registry.ProcessIdentity,
                "launch": session_registry.LaunchInfo,
                "registry_resolution": session_registry.SessionResolution,
                "registry_resume_info": session_registry.ResumeInfo,
                "registry_interrupted_turn": session_registry.InterruptedTurn,
            }
        )
        self._validated = {cls: name for name, cls in VALIDATED_TYPES.items()}
        self._enums = {
            "turn_start": turn_state.TurnStart,
            "turn_end": turn_state.TurnEnd,
            "publication": session_registry.PublicationState,
            "resolution": session_registry.Resolution,
        }

    def _field_names(self, cls: type) -> tuple[str, ...]:
        names = super()._field_names(cls)
        if issubclass(cls, state.SessionResumeState):
            return tuple(name for name in names if name not in ("last_action", "context_deliveries"))
        return names

    def encode(self, value: Any) -> service_types.Encoded:
        if isinstance(value, enum.Enum):
            name = next((name for name, kind in self._enums.items() if type(value) is kind), None)
            if name is None:
                raise UnsupportedStateEnum(type(value))
            return {"kind": "enum", "type": name, "name": value.name}
        if type(value) in self._validated:
            name = self._validated[type(value)]
            return {"kind": "validated", "type": name, "value": _adapter(name).dump_python(value, mode="json")}
        if type(value) in (set, frozenset):
            return {"kind": "frozenset" if type(value) is frozenset else "set", "items": [self.encode(item) for item in value]}
        return super().encode(value)

    def decode(self, value: Any) -> Any:
        if isinstance(value, dict):
            if value.get("kind") == "enum":
                return self._enums[value["type"]][value["name"]]
            if value.get("kind") == "validated":
                # strictな記録型も日時を文字列から戻せるよう、JSONとして検証する。 pyfltr: allow-comment
                return _adapter(value["type"]).validate_json(json.dumps(value["value"]))
            if value.get("kind") in ("set", "frozenset"):
                items = [self.decode(item) for item in value["items"]]
                return frozenset(items) if value["kind"] == "frozenset" else set(items)
        return super().decode(value)


@functools.cache
def _adapter(name: str) -> pydantic.TypeAdapter[Any]:
    return pydantic.TypeAdapter(VALIDATED_TYPES[name])


def _read_retry(count: object, first_at: object) -> state.RetryChain | None:
    return state.RetryChain(count, first_at) if type(count) is int and count > 0 and isinstance(first_at, str) else None


async def snapshot(session: state.SessionState) -> dict[str, service_types.Encoded]:
    """登録公開の完了を待ってから、保留・期限・追跡・配送段階を損失なくコピーする。  pyfltr: allow-comment

    完了を待つ間に、届いた通知が新しい登録公開を始めることがある。
    未保存の登録をコピーして移譲しないよう、未完了がないことを確かめてから待機なしでコピーする。
    2026-11-17、世代移譲の状態保存の応答を待つ間に始まった公開を写せず、継続指示の実行が失敗した。
    """
    while session.registration_pending:
        await session.drain_registration()
    with load_breakdown.measure("snapshot"):
        codec = _StateCodec()
        fields = [field.name for field in dataclasses.fields(session) if field.name not in _NON_WIRE_FIELDS]

        return {name: codec.encode(getattr(session, name)) for name in (*fields, *_STATE_PROJECTIONS)}


@load_breakdown.measure("restore")
def restore(payload: dict[str, service_types.Encoded]) -> state.SessionState:
    """受信側の既知schemaだけを復元し、同期資源と公開差分cacheは受信側で作る。"""
    declared = [field for field in dataclasses.fields(state.SessionState) if field.name not in _NON_WIRE_FIELDS]
    payload = {name: value for name, value in payload.items() if name not in _RETIRED_FIELDS}

    required = {
        field.name
        for field in declared
        if field.default is dataclasses.MISSING and field.default_factory is dataclasses.MISSING
    }
    projections = set(_STATE_PROJECTIONS)
    if not required | projections <= set(payload) <= {field.name for field in declared} | projections:
        raise ValueError("移譲元と移譲先のsession状態schemaが一致しません")
    codec = _StateCodec()
    values = {name: codec.decode(value) for name, value in payload.items()}
    item = values.pop("current_item")
    started_at = values.pop("current_item_started_at")
    active_item = state.ActiveItem(item, started_at) if isinstance(item, dict) and isinstance(started_at, str) else None
    pending = values.pop("effort_resume_turn")
    resuming = values.pop("effort_resuming")
    effort_resume = (
        turn_state.EffortResumeRunning()
        if resuming
        else turn_state.EffortResumePending(pending)
        if pending is not None
        else None
    )
    overload = _read_retry(values.pop("overload_resume_count"), values.pop("overload_first_at"))
    usage = _read_retry(values.pop("usage_limit_wait_count"), values.pop("usage_limit_first_at"))
    session = state.SessionState(
        _active_item=active_item, _effort_resume=effort_resume, _overload_retry=overload, _usage_limit_retry=usage, **values
    )

    for field in dataclasses.fields(session):
        if field.name.startswith("_published_registry_"):
            default = field.default
            if default is not dataclasses.MISSING:
                setattr(session, field.name, default)
    return session
