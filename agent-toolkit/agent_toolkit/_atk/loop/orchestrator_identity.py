"""今のオーケストレーターが呼んだatkを、スーパーバイザーの会話IDで実行し直す。  pyfltr: allow-comment

担当・レーン・WIのリースの所有者はスーパーバイザーの会話IDにそろえる（`children.py`）。
オーケストレーターが`atk wi process-loop exec --`を付け忘れても所有を交代で失わないよう、atkの入口で呼出元を判定する。
atkのすべての起動で通るため、判定に要る記録の読み取りだけを置き、子の起動の部品は一致したときだけ読み込む。
"""

from __future__ import annotations

import os
import pathlib
import subprocess
from collections.abc import Sequence

from agent_toolkit._atk.loop import state_file
from agent_toolkit._common import delegated_session, state_paths

WORK_DIRECTORY = "work"
"""オーケストレーターの作業ディレクトリの名前。スーパーバイザーが自分の記録の下に作る。  pyfltr: allow-comment"""


def supervisor_directory() -> pathlib.Path:
    return state_paths.state_dir() / "process-loop" / "supervisor"


def orchestrator_cwd() -> pathlib.Path:
    return supervisor_directory() / WORK_DIRECTORY


def own_session() -> str | None:
    for name in delegated_session.CURRENT_CONVERSATION_ENVS:
        if value := os.environ.get(name):
            return value
    return None


def rerun_as_supervisor(argv: Sequence[str]) -> int | None:
    """呼出元が今のオーケストレーターならスーパーバイザーの会話IDで実行し直して終了コードを返し、それ以外はNoneを返す。

    `atk wi process-loop`自身（交代の申し出など、オーケストレーター自身の会話IDで照合する操作）は対象にしない。
    pyfltr: allow-comment
    """
    if list(argv[:2]) == ["wi", "process-loop"]:
        return None
    state = state_file.current(supervisor_directory(), own_session())
    if state is None or not isinstance(supervisor := state.get("supervisor_id"), str) or not supervisor:
        return None
    # 子の起動の部品は重いため、オーケストレーターの呼び出しと分かったときだけ読み込む。  # pyfltr: allow-comment
    from agent_toolkit._atk.loop import children  # noqa: PLC0415

    return subprocess.run(children.argv(list(argv)), env=environment(supervisor), check=False).returncode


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
