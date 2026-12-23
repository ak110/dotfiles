import json
import types
import typing

from agent_toolkit._agents_server import service_state, state


def test_codec_round_trips_registry_resume_state() -> None:
    codec = service_state._StateCodec()
    stopped = {
        "child": state.RegistryResumeState(
            "child",
            "/project",
            None,
            None,
            "codex",
            excluded_candidates=frozenset({("codex", "model", "high")}),
            result_root_session_id="root",
        )
    }
    copied = codec.decode(json.loads(json.dumps(codec.encode(stopped))))
    assert copied == stopped

    assert type(copied["child"]) is state.RegistryResumeState


def test_resume_display_action_does_not_change_projection_schema() -> None:
    codec = service_state._StateCodec()
    session = state.SessionState("child", "/project", last_action="Read: 計画")
    stopped = state.SessionResumeState.from_session(session)
    payload = codec.encode(stopped)
    assert stopped.last_action == "Read: 計画"
    assert payload["kind"] == "dataclass"
    assert "last_action" not in payload["fields"]
    assert codec.decode(payload).last_action == ""


def _leaf_types(hint: object) -> set[type]:
    if isinstance(hint, typing.TypeAliasType):
        return _leaf_types(hint.__value__)
    origin = typing.get_origin(hint)
    if origin is typing.Literal:
        return set()
    if origin is not None:
        leaves = {origin} if isinstance(origin, type) and origin is not types.UnionType else set()
        return leaves.union(*(_leaf_types(arg) for arg in typing.get_args(hint)))
    if hint in (type(None), typing.Any, Ellipsis):
        return set()
    assert isinstance(hint, type), hint
    return {hint}


def test_every_saved_field_type_has_a_conversion() -> None:
    """保存する欄の宣言型が、変換できない型を含まないことを確かめる。

    2026-12-14、従量課金の仮計上の型を変換表へ足さずに保存し、値が入った時だけ保存が失敗した。
    pyfltr: allow-comment
    """
    codec = service_state._StateCodec()
    converted = {str, int, float, bool, list, tuple, dict, frozenset} | set(codec._names)
    pending = [(name, cls) for name, cls in codec._types.items()]
    seen: set[type] = set()
    while pending:
        name, hint = pending.pop()
        for cls in _leaf_types(hint) - seen:
            seen.add(cls)
            if typing.is_typeddict(cls):
                pending.append((name, dict))
                pending.extend((f"{name}.{key}", value) for key, value in typing.get_type_hints(cls).items())
                continue
            assert cls in converted, f"{name}: {cls.__qualname__}の変換がservice_stateにない"
            if cls in codec._names:
                # 型検査時だけimportする名前は、再公開しているstateの名前空間で解決する。 pyfltr: allow-comment
                hints = typing.get_type_hints(cls, localns=vars(state))
                pending.extend((f"{name}.{field}", hints[field]) for field in codec._field_names(cls))
