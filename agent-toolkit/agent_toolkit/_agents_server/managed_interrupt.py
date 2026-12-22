"""対話の会話から、process-loopが管理する会話の実行中のturnを中断する経路。  pyfltr: allow-comment

`agent-toolkit:intervene`で介入した会話は、オーケストレーターと別の管理領域・別の親の会話にいるため、
呼出元の会話を基準にする通常の`kill`では拒否される。
2026-12-18、介入した会話が、利用上限の解除を待つオーケストレーターのturnを中断できず、週次のリセットまで止まり続けた。

中断だけを、対話の会話からprocess-loopの配下の会話に限って、所有する管理サービスへ直接渡す。
呼出元の会話の状態は作らず、終了の結果と通知も回収しない（起動した親が`atk agents wait`で受け取る）。
runnerの担当は所有する管理サービスを持たないため、依頼をDBへ足す前に`check_agent`で同じ範囲に限る。
"""

from __future__ import annotations

import datetime
import json
import pathlib
from collections.abc import Iterator, Mapping
from typing import Any

from agent_toolkit._agents_server import service_owner_lookup, service_types
from agent_toolkit._atk.loop import orchestrator_identity, state_file
from agent_toolkit._common import (
    agents_db,
    delegated_session,
    json_lines,
    runtime_environment,
    service_distribution,
    session_launchers,
    session_record_paths,
    session_registry,
    storage_locations,
)
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check

OPERATION = "interrupt_managed"
_CODEX_INTERACTIVE_SOURCES = frozenset({"cli", "vscode"})
_FIRST_INPUT_SECONDS = 5
"""Antigravityの入力の履歴と会話の記録で、同じ最初の入力とみなす時刻の差。実記録の差は最大1秒だった。  pyfltr: allow-comment"""


def interactive_caller(environment: Mapping[str, str]) -> bool:
    """人が操作する対話の会話からの呼び出しか。確かめられない呼び出しは偽を返す。  pyfltr: allow-comment

    同じ会話の中のサブエージェントは環境変数で区別できないため、PreToolUseのhookが止める。
    """
    if delegated_session.is_delegated(environment) or environment.get("AGENT_TOOLKIT_RUN_SKILL_ID"):
        return False
    present = [(name, value) for name in delegated_session.CURRENT_CONVERSATION_ENVS if (value := environment.get(name))]
    if len(present) != 1:
        return False
    ((name, caller),) = present
    if name == "CLAUDE_CODE_SESSION_ID" and environment.get("CLAUDE_CODE_ENTRYPOINT") == "sdk-cli":
        return False
    if name == "CODEX_THREAD_ID" and not _interactive_codex(caller):
        return False
    if name == "ANTIGRAVITY_CONVERSATION_ID" and not interactive_antigravity(caller):
        return False
    return session_registry.resolve(caller).state is session_registry.Resolution.MISSING


def _interactive_codex(thread_id: str) -> bool:
    records = session_record_paths.find_codex_records(thread_id)
    if not records:
        return False
    try:
        with records[0].open(encoding="utf-8") as stream:
            first = json.loads(stream.readline())
    except OSError, UnicodeError, ValueError:
        return False
    metadata = first.get("payload") if isinstance(first, dict) else None
    source = metadata.get("source") if isinstance(metadata, dict) else None
    return isinstance(source, str) and source in _CODEX_INTERACTIVE_SOURCES


def interactive_antigravity(conversation_id: str) -> bool:
    """人が入力した会話か。画面のない実行とサブエージェントの会話は、入力の履歴に載らない。  pyfltr: allow-comment

    会話の最初の入力の行には会話IDがまだ無いため、本文と時刻が会話の記録の最初の入力と一致するかで判定する。
    2026-12-21にeuryaleとcirceで、最初の入力の記録が残り、同じ時刻の行がある対話の会話32件は全て本文も一致し、
    ほかの会話997件に時刻の近い行は無かった。
    """
    path = storage_locations.process_home() / ".gemini" / "antigravity-cli" / "history.jsonl"
    try:
        lines = json_lines.split_lines(path.read_text(encoding="utf-8"))
    except OSError, UnicodeError:
        return False
    unassigned = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        if row.get("conversationId") == conversation_id:
            return True
        if not row.get("conversationId"):
            unassigned.append(row)
    first = _antigravity_first_input(conversation_id)
    return first is not None and any(_same_input(row, *first) for row in unassigned)


def _antigravity_first_input(conversation_id: str) -> tuple[str, float] | None:
    """会話の記録の先頭が人の入力なら、その本文と時刻。サブエージェントの記録は別の種類の行で始まる。  pyfltr: allow-comment"""
    record = session_record_paths.antigravity_record(conversation_id)
    if record is None:
        return None
    try:
        with record.open(encoding="utf-8") as stream:
            row = json.loads(stream.readline())
        if row["type"] != "USER_INPUT" or row["source"] != "USER_EXPLICIT":
            return None
        head, _, rest = row["content"].partition("<USER_REQUEST>\n")
        body, end, _ = rest.partition("\n</USER_REQUEST>")
        if head or not end:
            return None
        return body, datetime.datetime.fromisoformat(row["created_at"]).timestamp()
    except OSError, UnicodeError, ValueError, TypeError, KeyError, AttributeError:
        return None


def _same_input(row: Mapping[str, Any], body: str, at: float) -> bool:
    display, timestamp = row.get("display"), row.get("timestamp")
    return (
        isinstance(display, str)
        and isinstance(timestamp, int | float)
        and abs(timestamp / 1000 - at) <= _FIRST_INPUT_SECONDS
        and display.split() == body.split()
    )


def _launchers(session_id: str) -> Iterator[str]:
    seen = {session_id}
    current: str | None = session_id
    while (current := session_launchers.launcher_of(current)) is not None and current not in seen:
        yield current
        seen.add(current)


def _managed(session_id: str, supervisor: str) -> bool:
    return supervisor in _launchers(session_id)


def _owner(session_id: str, caller: runtime_environment.CallerContext) -> service_types.ReadyTarget | None:
    instance = session_registry.resolve(session_id).server_instance
    if instance is None:
        return None
    services = service_distribution.normal_namespace(caller).parent
    for directory in sorted(services.iterdir()) if services.is_dir() else ():
        if service_distribution.NAMESPACE_NAME.fullmatch(directory.name):
            found = service_owner_lookup.lookup(directory, instance)
            if found is not None:
                return found
    return None


def _supervisor() -> str | None:
    found = (state_file.read(orchestrator_identity.supervisor_directory()) or {}).get("supervisor_id")
    return found if isinstance(found, str) and found else None


def launched_by_supervisor(caller: str | None, *, rerun_caller: str | None = None) -> bool:
    """会話`caller`が、process-loopのスーパーバイザーが起動したオーケストレーターか。  pyfltr: allow-comment

    Claudeの週次枠の保護が、process-loopの新しい作業（オーケストレーターが始める起動）を見分けるのに使う。
    スーパーバイザーが起動する監査役・定時便の公開担当と、レーンの担当など、オーケストレーターから先の会話は含めない。
    オーケストレーターは、`model_type`が`orchestrate`の登録か、スーパーバイザーの記録の今と歴代のオーケストレーターで見分ける。
    """
    if not session_launchers.valid_launcher(caller):
        return False
    state = state_file.read(orchestrator_identity.supervisor_directory()) or {}
    supervisor = orchestrator_identity.supervisor_of(state)
    if supervisor is None:
        return False
    if caller == supervisor and session_launchers.valid_launcher(rerun_caller):
        caller = rerun_caller
    if (agent_id := agents_db.seat(str(caller))) is not None:
        return orchestrator_identity.supervisor_of_agent(agent_id) is not None
    path = session_registry.registry_directory() / f"{caller}.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError, UnicodeError, json.JSONDecodeError:
        return False
    if (
        not isinstance(payload, dict)
        or session_launchers.valid_launcher(payload.get(session_launchers.LAUNCHER_KEY)) != supervisor
    ):
        return False
    if payload.get("model_type") == orchestrator_identity.MODEL_TYPE:
        return True
    rows = state.get("orchestrators")
    history = {row.get("session_id") for row in rows if isinstance(row, dict)} if isinstance(rows, list) else set()
    return caller == state.get("orchestrator") or caller in history


def covers(arguments: Mapping[str, Any]) -> bool:
    """`kill`の引数が、対話の会話ならこの経路で中断できる会話を指しているか。  pyfltr: allow-comment"""
    session_id = arguments.get("session_id")
    if not session_launchers.valid_launcher(session_id) or arguments.get("stop") or arguments.get("force"):
        return False
    supervisor = _supervisor()
    return supervisor is not None and _managed(str(session_id), supervisor)


def check_agent(arguments: Mapping[str, Any], environment: Mapping[str, str]) -> None:
    """process-loopの配下のrunnerの担当を止める操作を、起動した側と、対話の会話の中断に限る。  pyfltr: allow-comment"""
    session_id, supervisor = str(arguments["session_id"]), _supervisor()
    if supervisor is None or not _managed(session_id, supervisor):
        return
    agent_id = environment.get(agents_db.AGENT_ENV)
    callers = {value for value in (agent_id, delegated_session.current_conversation_session_id(environment)) if value}
    owners = {session_id, *_launchers(session_id)}
    state = state_file.read(orchestrator_identity.supervisor_directory())
    if (
        owners & agents_db.with_conversations(callers)
        or callers & orchestrator_identity.known_sessions(state)
        or orchestrator_identity.supervisor_of_agent(agent_id) is not None
        or covers(arguments)
        and interactive_caller(environment)
    ):
        return
    raise ActionableError(
        Check.OWNER.explain(f"process-loopの担当を止められるのは、起動した側と、対話の会話からの中断だけ: {session_id}"),
        next_action="対話の会話では`stop`と`force`を付けずに中断する。それ以外では、起動した側へ`atk agents notify`で頼む",
    )


def target(arguments: Mapping[str, Any], environment: Mapping[str, str]) -> service_types.ReadyTarget | None:
    """`kill`をこの経路で渡す所有側の管理サービスを返す。対象外なら`None`を返し、呼び出し側は通常の経路を使う。

    `stop`（資源の破棄）と`force`（強制停止）は広げない。
    pyfltr: allow-comment
    """
    if (
        delegated_session.current_conversation_session_id(environment) == _supervisor()
        or not covers(arguments)
        or not interactive_caller(environment)
    ):
        return None
    return _owner(str(arguments["session_id"]), runtime_environment.CallerContext(dict(environment), pathlib.Path.cwd()))
