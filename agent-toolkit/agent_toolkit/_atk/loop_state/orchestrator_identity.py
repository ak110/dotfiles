from __future__ import annotations

import json
import os
import pathlib
import subprocess
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from agent_toolkit._atk.loop_state import state_file
from agent_toolkit._atk.loop_state.state_file import supervisor_directory as supervisor_directory
from agent_toolkit._atk.loop_state.state_file import supervisor_of as supervisor_of
from agent_toolkit._common import delegated_session
lazy from agent_toolkit._atk import child_atk
lazy from agent_toolkit._common import agents_db, plugin_environment, session_launchers, shell_tokens

MODEL_TYPE = "orchestrate"
WORK_DIRECTORY = "work"
WAIT_REFUSED = {
    "status": "not_waited",
    "next_action": (
        "担当の終了と結果は、スーパーバイザーが本文つきの伝言で届ける。満員で断られた起動も、空いた時に伝言で知らせる。"
        "同じコマンドを再発行せず、要る起動と記録を済ませてターンを終える"
    ),
}


def orchestrator_cwd() -> pathlib.Path:
    return supervisor_directory() / WORK_DIRECTORY


def is_orchestrator_cwd(cwd: str) -> bool:
    try:
        return pathlib.Path(cwd).resolve() == orchestrator_cwd().resolve()
    except OSError, ValueError:
        return False


def is_orchestrator(session_id: str | None, agent_id: str | None) -> bool:
    return state_file.current(supervisor_directory(), session_id) is not None or supervisor_of_agent(agent_id) is not None


def own_session() -> str | None:
    for name in delegated_session.CURRENT_CONVERSATION_ENVS:
        if value := os.environ.get(name):
            return value
    return None


def supervisor() -> str | None:
    return supervisor_of(state_file.read(supervisor_directory()))


def known_sessions(state: dict[str, Any] | None, state_root: pathlib.Path | None = None) -> frozenset[str]:
    if state is None:
        return frozenset()
    rows = state.get("orchestrators")
    history = [row.get("session_id") for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    known = (supervisor_of(state), state.get("orchestrator"), *history)
    return agents_db.with_conversations((value for value in known if isinstance(value, str) and value), state_root)


def generations(state: Mapping[str, Any] | None, state_root: pathlib.Path) -> list[tuple[dict[str, Any], tuple[str, ...]]]:
    rows = (state or {}).get("orchestrators")
    rows = (
        [row for row in rows if isinstance(row, dict) and isinstance(row.get("session_id"), str)]
        if isinstance(rows, list)
        else []
    )
    found = []
    histories = {
        name: agents_db.conversation_history(name, state_root)
        for row in rows
        if agents_db.is_agent_id(name := row["session_id"])
    }
    for index, row in enumerate(rows):
        name = row["session_id"]
        if (history := histories.get(name)) is None:
            found.append((row, (name,)))
            continue
        start = history.index(row["conversation_id"]) if row.get("conversation_id") in history else 0
        following = next((later.get("conversation_id") for later in rows[index + 1 :] if later["session_id"] == name), None)
        end = history.index(following) if following in history else len(history)
        found.append((row, tuple(history[start:end])))
        histories[name] = history[end:]
    return found


def requested_by_current(request: Mapping[str, Any], state: Mapping[str, Any], state_root: pathlib.Path) -> bool:
    """世代の番号では、記録されるより先に後任が求めた時に、前の世代の求めと見分けられないため、求めた会話で照らす。
    pyfltr: allow-comment(判断の理由)
    """
    if request.get("session_id") != state.get("orchestrator"):
        return False
    conversation, rows = request.get("conversation_id"), generations(state, state_root)
    return conversation is None or bool(rows) and conversation in rows[-1][1]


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
    kept = set()
    if isinstance(current, str):
        kept = {current, (agents_db.read(current, state_root) or {}).get("conversation_id")}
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
    return state_file.is_running(supervisor_directory()) and is_orchestrator(session_id, agent_id)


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
    if caller != supervisor and shell_tokens.is_agents_wait_arguments(argv) and state_file.is_running(supervisor_directory()):
        # ターンが続く間は伝言を渡せず、待つと、届いた伝言の処置が待機の上限まで遅れる。 pyfltr: allow-comment(判断の理由)
        print(json.dumps(WAIT_REFUSED, ensure_ascii=False), flush=True)
        return 0
    env = environment(supervisor)
    env[delegated_session.RERUN_CALLER] = caller
    return subprocess.run(child_atk.argv(list(argv)), env=env, check=False).returncode


def environment(supervisor: str) -> dict[str, str]:
    caller = {key: value for key, value in os.environ.items() if key not in delegated_session.CURRENT_CONVERSATION_ENVS}
    env = plugin_environment.launch_environment(child_atk.PLUGIN_ROOT, caller)
    env["CLAUDE_CODE_SESSION_ID"] = supervisor
    env.pop(agents_db.AGENT_ENV, None)
    return env
