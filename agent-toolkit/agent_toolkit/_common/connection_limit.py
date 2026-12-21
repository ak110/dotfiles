from collections.abc import Mapping
from pathlib import Path
from typing import Literal, NamedTuple

from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._common import (
    atomic_file,
    delivery_class,
    next_action,
    runtime_environment,
    session_launchers,
    session_registry,
)

ENV = "AGENT_TOOLKIT_CONVERSATION_CONNECTION"


type ConnectionKind = Literal["subscription", "credits", "payg"]


class ConnectionLimit(NamedTuple):
    engine: str
    kind: ConnectionKind

    def to_environment(self) -> str:
        return f"{self.engine}:{self.kind}"

    def require_match(self, engine: str, kind: str | None) -> None:
        if self != (engine, kind):
            # 追送では本文を渡す前の検査であり、この会話へは送り直しても通らない。  pyfltr: allow-comment
            raise delivery_class.mark(
                next_action.ActionableError(
                    Check.AUTHORITY.explain(
                        f"起点の接続は {self.to_environment()} に固定されています。指定した接続では実行できません。"
                    ),
                    next_action="起点と同じ製品・接続を使用する会話を選ぶ",
                ),
                delivery_class.REJECTED,
            )


def read(environment: Mapping[str, str]) -> ConnectionLimit | None:
    value = environment.get(ENV)
    if value is None:
        return None
    engine, separator, kind = value.partition(":")
    if not separator or engine not in {"claude", "codex"} or kind not in {"subscription", "credits", "payg"}:
        raise ValueError("起点の接続指定が不正です。モデル起動コマンドから起動し直してください。")
    return ConnectionLimit(engine, kind)


def current() -> ConnectionLimit | None:
    return read(runtime_environment.environment())


def preserve(previous: Mapping[str, str], received: Mapping[str, str]) -> dict[str, str]:
    result = dict(received)
    if selected := read(previous):
        if requested := read(received):
            selected.require_match(*requested)
        result[ENV] = selected.to_environment()
    return result


def _path(session_id: str, state_root: Path | None = None) -> Path:
    if not session_launchers.valid_launcher(session_id):
        raise ValueError("接続の制限を記録する会話IDが不正です。")
    return session_registry.registry_directory(state_root) / "connection-limits" / f"{session_id}.txt"


def recorded(session_id: str, state_root: Path | None = None) -> ConnectionLimit | None:
    try:
        text = _path(session_id, state_root).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    return read({ENV: text})


def bind_session(session_id: str, received: Mapping[str, str], state_root: Path | None = None) -> dict[str, str]:
    # 別プロセスのMCP再接続や世代交代では元の起動環境を失うため、会話IDで上限を復元する。 pyfltr: allow-comment
    incoming = read(received)
    if incoming is None:
        saved = recorded(session_id, state_root)
    else:
        with session_registry.registry_lock(session_id, state_root=state_root):
            saved = recorded(session_id, state_root)
            if saved is not None:
                saved.require_match(*incoming)
            else:
                atomic_file.atomic_write(_path(session_id, state_root), incoming.to_environment())
    return preserve({ENV: saved.to_environment()} if saved is not None else {}, received)


def require_session_scope(session_id: str, state_root: Path | None = None) -> None:
    if (required := recorded(session_id, state_root)) is not None:
        scope = current()
        if scope is None:
            raise next_action.ActionableError(
                Check.AUTHORITY.explain(f"対象会話の接続は {required.to_environment()} に固定されています。"),
                next_action="同じ接続を明示して起点の会話から再実行する",
            )
        required.require_match(*scope)
