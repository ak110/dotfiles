"""対話の会話から、process-loopが管理する会話の実行中のturnを中断する経路。  pyfltr: allow-comment

`agent-toolkit:intervene`で介入した会話は、オーケストレーターと別の管理領域・別の親の会話にいるため、
呼出元の会話を基準にする通常の`kill`では拒否される。
2026-12-18、介入した会話が、利用上限の解除を待つオーケストレーターのturnを中断できず、週次のリセットまで止まり続けた。

中断だけを、対話の会話からprocess-loopの配下の会話に限って、所有する管理サービスへ直接渡す。
呼出元の会話の状態は作らず、終了の結果と通知も回収しない（起動した親が`atk agents wait`で受け取る）。
"""

from __future__ import annotations

import json
import pathlib
from collections.abc import Mapping
from typing import Any

from agent_toolkit._agents_server import service_owner_lookup, service_types
from agent_toolkit._atk.loop import orchestrator_identity, state_file
from agent_toolkit._common import (
    delegated_session,
    json_lines,
    runtime_environment,
    service_distribution,
    session_launchers,
    session_record_paths,
    session_registry,
    storage_locations,
)

OPERATION = "interrupt_managed"
_CODEX_INTERACTIVE_SOURCES = frozenset({"cli", "vscode"})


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

    2026-12-21にeuryaleとcirceで、対話の会話45件だけが載り、委譲先の会話366件とサブエージェントの会話は0件だった。
    """
    path = storage_locations.process_home() / ".gemini" / "antigravity-cli" / "history.jsonl"
    try:
        lines = json_lines.split_lines(path.read_text(encoding="utf-8"))
    except OSError, UnicodeError:
        return False
    for line in lines:
        if conversation_id not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("conversationId") == conversation_id:
            return True
    return False


def _managed(session_id: str, supervisor: str) -> bool:
    directory = session_registry.registry_directory()
    seen = {session_id}
    current: str | None = session_id
    while (current := session_launchers.read_launcher(directory / f"{current}.json")) is not None and current not in seen:
        if current == supervisor:
            return True
        seen.add(current)
    return False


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


def covers(arguments: Mapping[str, Any]) -> bool:
    """`kill`の引数が、対話の会話ならこの経路で中断できる会話を指しているか。  pyfltr: allow-comment"""
    session_id = arguments.get("session_id")
    if not session_launchers.valid_launcher(session_id) or arguments.get("stop") or arguments.get("force"):
        return False
    supervisor = _supervisor()
    return supervisor is not None and _managed(str(session_id), supervisor)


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
