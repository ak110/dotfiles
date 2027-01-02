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
NO_PAYG_ENV = "AGENT_TOOLKIT_CONVERSATION_NO_PAYG"
_CODEX_AUTO_RESET_ENV = "AGENT_TOOLKIT_CONFIG_CODEX_AUTO_RESET"


type ConnectionKind = Literal["subscription", "credits", "payg"]


class ConnectionLimit(NamedTuple):
    engine: str
    kind: ConnectionKind
    prepaid: bool = False

    def to_environment(self) -> str:
        return f"{self.engine}:{self.kind}"

    def allowed_kinds(self) -> frozenset[ConnectionKind]:
        return frozenset({"credits", "subscription"}) if self.prepaid else frozenset({self.kind})

    def allows(self, engine: str, kind: str | None) -> bool:
        return self.engine == engine and kind in self.allowed_kinds()

    def waits_on_exhaustion(self) -> bool:
        return self.prepaid or self.kind == "subscription"

    def require_match(self, engine: str, kind: str | None) -> None:
        if not self.allows(engine, kind):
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
    if not separator or engine not in {"claude", "codex", "agy"} or kind not in {"subscription", "credits", "payg"}:
        raise ValueError("起点の接続指定が不正です。モデル起動コマンドから起動し直してください。")
    prepaid = kind == "subscription" and (environment.get(NO_PAYG_ENV) == "1" or _keeps_reset_credit(environment))
    return ConnectionLimit(engine, kind, prepaid=prepaid)


def current() -> ConnectionLimit | None:
    return read(runtime_environment.environment())


def preserve(previous: Mapping[str, str], received: Mapping[str, str]) -> dict[str, str]:
    result = dict(received)
    if selected := read(previous):
        if requested := read(received):
            selected.require_match(requested.engine, requested.kind)
        result[ENV] = selected.to_environment()
        if selected.prepaid:
            result[NO_PAYG_ENV] = "1"
        else:
            result.pop(NO_PAYG_ENV, None)
        if _CODEX_AUTO_RESET_ENV in previous:
            result[_CODEX_AUTO_RESET_ENV] = previous[_CODEX_AUTO_RESET_ENV]
    return result


def subscription_only(engine: str, environment: Mapping[str, str]) -> dict[str, str]:
    """余った枠で進める仕事が従量課金とリセット権を使わないようにする。 pyfltr: allow-comment(判断の理由)"""
    selected = ConnectionLimit(engine, "subscription", prepaid=True)
    return preserve({ENV: selected.to_environment(), NO_PAYG_ENV: "1", _CODEX_AUTO_RESET_ENV: "false"}, environment)


def _keeps_reset_credit(environment: Mapping[str, str]) -> bool:
    return environment.get(_CODEX_AUTO_RESET_ENV) == "false"


def _path(session_id: str, state_root: Path | None = None) -> Path:
    if not session_launchers.valid_launcher(session_id):
        raise ValueError("接続の制限を記録する会話IDが不正です。")
    return session_registry.registry_directory(state_root) / "connection-limits" / f"{session_id}.txt"


def _reset_mark(session_id: str, state_root: Path | None) -> Path:
    # 接続のファイルへ書き足すと、同時に動く前のバージョンがその登録を読めずに止まる。 pyfltr: allow-comment(判断の理由)
    return _path(session_id, state_root).with_suffix(".keep-reset-credit")


def _no_payg_mark(session_id: str, state_root: Path | None) -> Path:
    # 接続のファイルへ書き足すと、同時に動く前のバージョンがその登録を読めずに止まる。 pyfltr: allow-comment(判断の理由)
    return _path(session_id, state_root).with_suffix(".no-payg")


def recorded(session_id: str, state_root: Path | None = None) -> ConnectionLimit | None:
    try:
        text = _path(session_id, state_root).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    env: dict[str, str] = {ENV: text}
    if _no_payg_mark(session_id, state_root).exists() or _reset_mark(session_id, state_root).exists():
        env[NO_PAYG_ENV] = "1"
    return read(env)


def bind_session(session_id: str, received: Mapping[str, str], state_root: Path | None = None) -> dict[str, str]:
    # 別プロセスのMCP再接続や世代交代では元の起動環境を失うため、会話IDで上限を復元する。
    # pyfltr: allow-comment(判断の理由)
    incoming = read(received)
    mark = _reset_mark(session_id, state_root)
    no_payg = _no_payg_mark(session_id, state_root)
    if incoming is None:
        saved = recorded(session_id, state_root)
    else:
        with session_registry.registry_lock(session_id, state_root=state_root):
            saved = recorded(session_id, state_root)
            if saved is not None:
                saved.require_match(incoming.engine, incoming.kind)
            # 接続を先に書くと、間で止まった時に、リセット権を使える登録が残る。 pyfltr: allow-comment(判断の理由)
            if _keeps_reset_credit(received) and not mark.exists():
                atomic_file.atomic_write(mark, "")
            if incoming.prepaid and not no_payg.exists():
                atomic_file.atomic_write(no_payg, "")
            if saved is None:
                atomic_file.atomic_write(_path(session_id, state_root), incoming.to_environment())
    if saved is None:
        return preserve({}, received)
    extra: dict[str, str] = {}
    if mark.exists():
        extra[_CODEX_AUTO_RESET_ENV] = "false"
    if saved.prepaid or no_payg.exists():
        extra[NO_PAYG_ENV] = "1"
    return preserve({ENV: saved.to_environment(), **extra}, received)


def require_session_scope(session_id: str, state_root: Path | None = None) -> None:
    if (required := recorded(session_id, state_root)) is not None:
        scope = current()
        if scope is None:
            raise next_action.ActionableError(
                Check.AUTHORITY.explain(f"対象会話の接続は {required.to_environment()} に固定されています。"),
                next_action="同じ接続を明示して起点の会話から再実行する",
            )
        required.require_match(scope.engine, scope.kind)
