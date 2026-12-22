"""今のオーケストレーターの会話を、スーパーバイザーの会話IDと同じ所有者として扱う。  pyfltr: allow-comment

担当・レーン・WIのリースの所有者はスーパーバイザーの会話IDにそろえる（`children.py`）。
オーケストレーターが`atk wi process-loop exec --`を付け忘れても所有を交代で失わないよう、atkの入口で呼出元を判定し、
スーパーバイザーの会話IDで実行し直す。
atkの入口を通らないMCPは、所有の照合で`owner_conversations`を使う。
atkのすべての起動で通るため、判定に要る記録の読み取りだけを置き、子の起動の部品は一致したときだけ読み込む。
"""

from __future__ import annotations

import os
import pathlib
import subprocess
from collections.abc import Iterable, Sequence
from typing import Any

from agent_toolkit._atk.loop import state_file
from agent_toolkit._common import delegated_session, state_paths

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


def owner_conversations(session_id: str, state_root: pathlib.Path) -> frozenset[str]:
    """所有の照合で`session_id`と同じ所有者とみなす会話。  pyfltr: allow-comment

    MCPで起動した担当の起動元と引き継ぎ記録の`owner`には、オーケストレーター自身の会話IDが残る。
    呼出元がスーパーバイザーか今のオーケストレーターなら、スーパーバイザーと歴代のオーケストレーターの全てを返す。
    担当と、交代した前のオーケストレーターからの呼び出しは、自分の会話だけにする。
    """
    state = state_file.read(supervisor_directory(state_root))
    supervisor = supervisor_of(state)
    if state is None or supervisor is None or session_id not in (supervisor, state.get("orchestrator")):
        return frozenset({session_id})
    rows = state.get("orchestrators")
    history = [row.get("session_id") for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    return frozenset({session_id, supervisor, *(value for value in history if isinstance(value, str) and value)})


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
    return owner_conversations(supervisor, state_root) - {supervisor, state.get("orchestrator")}


def in_process_loop(sessions: Iterable[str | None]) -> bool:
    """会話か所有ルートのどれかが、process-loopのスーパーバイザーか歴代のオーケストレーターかを返す。  pyfltr: allow-comment"""
    supervisor = supervisor_of(state_file.read(supervisor_directory()))
    if supervisor is None:
        return False
    owners = owner_conversations(supervisor, state_paths.state_dir())
    return any(session in owners for session in sessions if session)


def rerun_as_supervisor(argv: Sequence[str]) -> int | None:
    """呼出元が今のオーケストレーターならスーパーバイザーの会話IDで実行し直して終了コードを返し、それ以外はNoneを返す。

    `atk wi process-loop`自身（交代の申し出など、オーケストレーター自身の会話IDで照合する操作）は対象にしない。
    pyfltr: allow-comment
    """
    if list(argv[:2]) == ["wi", "process-loop"]:
        return None
    caller = own_session()
    state = state_file.current(supervisor_directory(), caller)
    if not caller or (supervisor := supervisor_of(state)) is None:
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
    return env
