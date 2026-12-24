"""今のオーケストレーターの会話を、スーパーバイザーの会話IDと同じ所有者として扱う。  pyfltr: allow-comment

担当・レーン・WIのリースの所有者はスーパーバイザーの会話IDにそろえる（`children.py`）。
所有を交代で失わないよう、atkの入口で呼出元を判定し、
スーパーバイザーの会話IDで実行し直す。
atkの入口を通らないMCPは、所有の照合で`owner_conversations`を使う。
atkのすべての起動で通るため、判定に要る記録の読み取りだけを置き、子の起動の部品は一致したときだけ読み込む。
"""

from __future__ import annotations

import os
import pathlib
import subprocess
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from agent_toolkit._atk.loop import state_file
from agent_toolkit._common import delegated_session, state_paths
lazy from agent_toolkit._common import agents_db, session_launchers

MODEL_TYPE = "orchestrate"
"""オーケストレーターを起動する時の`model_type`。  pyfltr: allow-comment"""
WORK_DIRECTORY = "work"
"""オーケストレーターの作業ディレクトリの名前。スーパーバイザーが自分の記録の下に作る。  pyfltr: allow-comment"""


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
    """スーパーバイザーと、今と歴代のオーケストレーターの全ての識別子（担当のIDと会話のID）。  pyfltr: allow-comment"""
    if state is None:
        return frozenset()
    rows = state.get("orchestrators")
    history = [row.get("session_id") for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    known = (supervisor_of(state), state.get("orchestrator"), *history)
    return agents_db.with_conversations((value for value in known if isinstance(value, str) and value), state_root)


def generations(state: Mapping[str, Any] | None, state_root: pathlib.Path) -> list[tuple[dict[str, Any], tuple[str, ...]]]:
    """歴代のオーケストレーターの記録と、その世代の会話のIDを、始めた順に返す。

    世代が替わっても担当のIDは変わらないため、担当の会話の並びを、世代を始めた会話で区切る。  pyfltr: allow-comment
    """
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
        # 刈り込んだ世代の会話は、残る最初の世代に含めない。  # pyfltr: allow-comment
        start = history.index(row["conversation_id"]) if row.get("conversation_id") in history else 0
        following = next((later.get("conversation_id") for later in rows[index + 1 :] if later["session_id"] == name), None)
        end = history.index(following) if following in history else len(history)
        found.append((row, tuple(history[start:end])))
        histories[name] = history[end:]
    return found


def requested_by_current(request: Mapping[str, Any], state: Mapping[str, Any], state_root: pathlib.Path) -> bool:
    """`handoff.json`の交代の求めが、今の世代のオーケストレーターのものか。

    交代の後も担当のIDは変わらないため、求めた会話も照らす。
    世代の番号では、記録されるより先に後任が求めた時に、前の世代の求めと見分けられない。
    会話を書かない前の版の求めは、担当のIDだけで決める。  pyfltr: allow-comment
    """
    if request.get("session_id") != state.get("orchestrator"):
        return False
    conversation, rows = request.get("conversation_id"), generations(state, state_root)
    return conversation is None or bool(rows) and conversation in rows[-1][1]


def owner_conversations(session_id: str, state_root: pathlib.Path) -> frozenset[str]:
    """所有の照合で`session_id`と同じ所有者とみなす会話。  pyfltr: allow-comment

    MCPで起動した担当の起動元と引き継ぎ記録の`owner`には、オーケストレーター自身の会話IDが残る。
    呼出元がスーパーバイザーか今のオーケストレーターなら、スーパーバイザーと歴代のオーケストレーターの全てを返す。
    担当と、交代した前のオーケストレーターからの呼び出しは、自分の会話だけにする。
    """
    directory = supervisor_directory(state_root)
    state = state_file.read(directory)
    supervisor = supervisor_of(state)
    if supervisor is None or session_id != supervisor and state_file.current(directory, session_id) is None:
        return frozenset({session_id})
    return known_sessions(state, state_root) | {session_id}


def supervisor_for(session_id: str, state_root: pathlib.Path) -> str:
    """今のオーケストレーターならスーパーバイザーの会話ID、それ以外は`session_id`を返す。  pyfltr: allow-comment

    オーケストレーターの`atk agents wait`はスーパーバイザーの会話IDで待つため、担当の引き取り先もそろえる。
    """
    return supervisor_of(state_file.current(supervisor_directory(state_root), session_id)) or session_id


def retired_orchestrators(supervisor: str, state_root: pathlib.Path) -> frozenset[str]:
    """`supervisor`がスーパーバイザーの会話の時に、交代したオーケストレーターの全ての会話を返す。  pyfltr: allow-comment"""
    state = state_file.read(supervisor_directory(state_root))
    if state is None or supervisor != supervisor_of(state):
        return frozenset()
    current = state.get("orchestrator")
    kept = set()
    if isinstance(current, str):
        kept = {current, (agents_db.read(current, state_root) or {}).get("conversation_id")}
    return known_sessions(state, state_root) - {supervisor} - kept


def in_process_loop(sessions: Iterable[str | None]) -> bool:
    """会話か所有ルートのどれかが、process-loopのスーパーバイザーか歴代のオーケストレーターかを返す。  pyfltr: allow-comment"""
    state = state_file.read(supervisor_directory())
    if supervisor_of(state) is None:
        return False
    owners = known_sessions(state)
    return any(session in owners for session in sessions if session)


def supervisor_of_agent(agent_id: str | None) -> str | None:
    """runnerの担当がオーケストレーターなら、起動したスーパーバイザーの会話IDを返す。  pyfltr: allow-comment

    起動した直後は、スーパーバイザーの記録にまだ載らないため、担当の起動の記録で見分ける。
    """
    if not agent_id or (supervisor := supervisor_of(state_file.read(supervisor_directory()))) is None:
        return None
    if session_launchers.launcher_of(agent_id) != supervisor:
        return None
    return supervisor if (agents_db.read(agent_id) or {}).get("model_type") == MODEL_TYPE else None


def ends_are_delivered(session_id: str | None, agent_id: str | None = None) -> bool:
    """呼出元が今のオーケストレーターで、担当の終了を、動いているスーパーバイザーが本文つきの伝言で届けるか。

    会話のIDか担当のIDのどちらかで見分ける。確かめられない時は偽を返し、呼出元に自分で待たせる。  pyfltr: allow-comment
    """
    directory = supervisor_directory()
    if not state_file.is_running(directory):
        return False
    return state_file.current(directory, session_id) is not None or supervisor_of_agent(agent_id) is not None


def _incoming(agent_id: str | None) -> bool:
    """起動した直後で、スーパーバイザーがまだ記録していないオーケストレーターか。  pyfltr: allow-comment"""
    return supervisor_of_agent(agent_id) is not None and agent_id not in known_sessions(state_file.read(supervisor_directory()))


def rerun_as_supervisor(argv: Sequence[str]) -> int | None:
    """呼出元が今のオーケストレーターならスーパーバイザーの会話IDで実行し直して終了コードを返し、それ以外はNoneを返す。

    `atk wi process-loop`自身（交代の申し出など、オーケストレーター自身の会話IDで照合する操作）は対象にしない。
    pyfltr: allow-comment
    """
    if list(argv[:2]) == ["wi", "process-loop"]:
        return None
    caller = own_session()
    supervisor = supervisor_of(state_file.current(supervisor_directory(), caller))
    if supervisor is None and _incoming(agent_id := os.environ.get(agents_db.AGENT_ENV)):
        supervisor = supervisor_of_agent(agent_id)
    if not caller or supervisor is None:
        return None
    # 子の起動の部品は重いため、オーケストレーターの呼び出しと分かったときだけ読み込む。  # pyfltr: allow-comment
    from agent_toolkit._atk.loop import children  # noqa: PLC0415

    env = environment(supervisor)
    env[delegated_session.RERUN_CALLER] = caller
    return subprocess.run(children.argv(list(argv)), env=env, check=False).returncode


def environment(supervisor: str) -> dict[str, str]:
    """呼出元の環境を保ち、会話IDだけをスーパーバイザーの会話IDに替える。  pyfltr: allow-comment

    エージェント種別の判定（`CLAUDECODE`など）は呼出元のものを使う。
    入口は起動層が足した配布rootの`PYTHONPATH`を戻した後に呼ぶため、子が`-m agent_toolkit.atk`を解決できるよう、
    `children.environment`と同じく`direct_environment`で配布rootを`PYTHONPATH`へ入れ直す。
    """
    from agent_toolkit._atk.loop import children  # noqa: PLC0415
    from agent_toolkit._common import plugin_environment  # noqa: PLC0415

    caller = {key: value for key, value in os.environ.items() if key not in delegated_session.CURRENT_CONVERSATION_ENVS}
    env = plugin_environment.direct_environment(children.PLUGIN_ROOT, caller)
    env["CLAUDE_CODE_SESSION_ID"] = supervisor
    # 担当の親もスーパーバイザーにし、交代の後も同じ宛先で結果を受け取る。  # pyfltr: allow-comment
    env.pop(agents_db.AGENT_ENV, None)
    return env
