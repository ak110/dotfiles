from __future__ import annotations

import os
import pathlib
import subprocess
from collections.abc import Iterable, Sequence
from typing import Any

from agent_toolkit._atk.loop import state_file
from agent_toolkit._common import delegated_session, state_paths
lazy from agent_toolkit._common import agents_db, session_launchers

MODEL_TYPE = "orchestrate"
WORK_DIRECTORY = "work"


def supervisor_directory(state_root: pathlib.Path | None = None) -> pathlib.Path:
    return (state_root or state_paths.state_dir()) / "process-loop" / "supervisor"


def orchestrator_cwd() -> pathlib.Path:
    return supervisor_directory() / WORK_DIRECTORY


def own_session() -> str | None:
    for name in delegated_session.CURRENT_CONVERSATION_ENVS:
        if value := os.environ.get(name):
            return value
    return None


def supervisor_of(state: dict[str, Any] | None) -> str | None:
    supervisor = None if state is None else state.get("supervisor_id")
    return supervisor if isinstance(supervisor, str) and supervisor else None


def supervisor() -> str | None:
    return supervisor_of(state_file.read(supervisor_directory()))


def known_sessions(state: dict[str, Any] | None, state_root: pathlib.Path | None = None) -> frozenset[str]:
    if state is None:
        return frozenset()
    rows = state.get("orchestrators")
    history = [row.get("session_id") for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    known = (supervisor_of(state), state.get("orchestrator"), *history)
    return agents_db.with_conversations((value for value in known if isinstance(value, str) and value), state_root)


def owner_conversations(session_id: str, state_root: pathlib.Path) -> frozenset[str]:
    directory = supervisor_directory(state_root)
    state = state_file.read(directory)
    supervisor = supervisor_of(state)
    if supervisor is None or session_id != supervisor and state_file.current(directory, session_id) is None:
        return frozenset({session_id})
    return known_sessions(state, state_root) | {session_id}


def supervisor_for(session_id: str, state_root: pathlib.Path) -> str:
    """オーケストレーターの`atk agents wait`はスーパーバイザーの会話IDで待つため、担当の引き取り先もそろえる。
    pyfltr: allow-comment(判断の理由)
    """
    return supervisor_of(state_file.current(supervisor_directory(state_root), session_id)) or session_id


def retired_orchestrators(supervisor: str, state_root: pathlib.Path) -> frozenset[str]:
    state = state_file.read(supervisor_directory(state_root))
    if state is None or supervisor != supervisor_of(state):
        return frozenset()
    current = state.get("orchestrator")
    kept = agents_db.with_conversations([current] if isinstance(current, str) else [], state_root)
    return known_sessions(state, state_root) - {supervisor} - kept


def in_process_loop(sessions: Iterable[str | None]) -> bool:
    state = state_file.read(supervisor_directory())
    if supervisor_of(state) is None:
        return False
    owners = known_sessions(state)
    return any(session in owners for session in sessions if session)


def supervisor_of_agent(agent_id: str | None) -> str | None:
    """起動した直後は、スーパーバイザーの記録にまだ載らないため、担当の起動の記録で見分ける。
    pyfltr: allow-comment(判断の理由)
    """
    if not agent_id or (supervisor := supervisor_of(state_file.read(supervisor_directory()))) is None:
        return None
    if session_launchers.launcher_of(agent_id) != supervisor:
        return None
    return supervisor if (agents_db.read(agent_id) or {}).get("model_type") == MODEL_TYPE else None


def ends_are_delivered(session_id: str | None, agent_id: str | None = None) -> bool:
    directory = supervisor_directory()
    if not state_file.is_running(directory):
        return False
    return state_file.current(directory, session_id) is not None or supervisor_of_agent(agent_id) is not None


def _incoming(agent_id: str | None) -> bool:
    return supervisor_of_agent(agent_id) is not None and agent_id not in known_sessions(state_file.read(supervisor_directory()))


def rerun_as_supervisor(argv: Sequence[str]) -> int | None:
    if list(argv[:2]) == ["wi", "process-loop"]:
        return None
    caller = own_session()
    supervisor = supervisor_of(state_file.current(supervisor_directory(), caller))
    if supervisor is None and _incoming(agent_id := os.environ.get(agents_db.AGENT_ENV)):
        supervisor = supervisor_of_agent(agent_id)
    if not caller or supervisor is None:
        return None
    from agent_toolkit._atk.loop import children  # noqa: PLC0415

    env = environment(supervisor)
    env[delegated_session.RERUN_CALLER] = caller
    return subprocess.run(children.argv(list(argv)), env=env, check=False).returncode


def environment(supervisor: str) -> dict[str, str]:
    from agent_toolkit._atk.loop import children  # noqa: PLC0415
    from agent_toolkit._common import plugin_environment  # noqa: PLC0415

    caller = {key: value for key, value in os.environ.items() if key not in delegated_session.CURRENT_CONVERSATION_ENVS}
    env = plugin_environment.direct_environment(children.PLUGIN_ROOT, caller)
    env["CLAUDE_CODE_SESSION_ID"] = supervisor
    env.pop(agents_db.AGENT_ENV, None)
    return env
