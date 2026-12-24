"""オーケストレーターの呼び出しを実行し直す子を、起動部分と同じ環境から実際に起動して確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import os
import pathlib

import pytest

from agent_toolkit._atk.loop import children
from agent_toolkit._atk.loop_state import orchestrator_identity
from agent_toolkit._common import agents_db, plugin_environment, storage_locations
from agent_toolkit._testing import dependency_only_python, subprocess_diagnostics


@pytest.mark.parametrize(
    "args",
    [
        pytest.param(["serve", "versions", "--help"], id="entry"),
    ],
)
def test_rerun_child_loads_agent_toolkit_without_inherited_pythonpath(tmp_path: pathlib.Path, args: list[str]) -> None:
    """今のオーケストレーターの呼び出しを実行し直す子が、起動部分（`scripts/launch.py`）から起動しても動く。

    atk-launcherとuvの経路はどちらも`launch.py`へ委ね、`launch.py`は準備済みの共有依存環境のPythonで`atk.py`を起動する。
    共有依存環境は`agent_toolkit`を持たないため、依存だけを持つ環境をその場所へ作って同じ条件にする。
    呼出元の`PYTHONPATH`は無く、作業ディレクトリは配布rootの外にする。  pyfltr: allow-comment
    """
    storage = tmp_path / "storage"
    supervisor = storage / "state" / "agent-toolkit" / "process-loop" / "supervisor"
    supervisor.mkdir(parents=True)
    (supervisor / "state.json").write_text(
        json.dumps({"orchestrator": "orchestrator-1", "supervisor_id": "supervisor-1"}), encoding="utf-8"
    )
    caller = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    caller[storage_locations.STORAGE_ROOT_ENV] = str(storage)
    caller[plugin_environment.RUNTIME_DATA_ENV] = str(tmp_path / "runtime")
    caller["CLAUDE_CODE_SESSION_ID"] = "orchestrator-1"
    selected = plugin_environment.project_environment(children.PLUGIN_ROOT, caller)
    python = dependency_only_python.create(selected)
    (selected / plugin_environment._READY_FILE).write_text("ready\n", encoding="utf-8")  # noqa: SLF001
    work = tmp_path / "work"
    work.mkdir()

    result = subprocess_diagnostics.run_with_timeout_diagnostics(
        [str(python), str(children.PLUGIN_ROOT / "scripts" / "launch.py"), "agent_toolkit/atk.py", *args],
        env=caller,
        cwd=work,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )

    assert "No module named 'agent_toolkit'" not in result.stderr, result.stderr
    assert result.returncode == 0, result.stderr


def test_generations_split_the_conversations_of_an_unchanged_agent(tmp_path: pathlib.Path) -> None:
    """担当のIDが同じ世代は、世代を始めた会話で区切る。前の版の世代や刈り込んだ世代と混ざらない。  pyfltr: allow-comment"""
    columns = dict.fromkeys(("owner_root", "owner_writer", "launcher", "cwd", "plugin_root"), "x")
    with agents_db.connect(tmp_path) as connection:
        agent_id = agents_db.adopt(connection, "c0", caller={}, resume={}, row={"turn_seq": 1}, **columns)
        for conversation in ("c1", "c2", "c3"):
            agents_db.update(connection, agent_id, conv_id=conversation, opening=None)
    rows = [
        {"generation": 1, "session_id": "legacy"},
        {"generation": 3, "session_id": agent_id, "conversation_id": "c1"},
        {"generation": 4, "session_id": agent_id, "conversation_id": "c3"},
    ]
    state = {"supervisor_id": "sup", "orchestrator": agent_id, "orchestrators": rows}
    assert [names for _, names in orchestrator_identity.generations(state, tmp_path)] == [("legacy",), ("c1", "c2"), ("c3",)]
    directory = orchestrator_identity.supervisor_directory(tmp_path)
    directory.mkdir(parents=True)
    (directory / "state.json").write_text(json.dumps(state), encoding="utf-8")
    retired = orchestrator_identity.retired_orchestrators("sup", tmp_path)
    assert retired == {"legacy", "c0", "c1", "c2"}, "今の会話だけを現役とする"
    for conversation, expected in (("c3", True), ("c2", False), (None, True)):
        request = {"session_id": agent_id, "conversation_id": conversation}
        assert orchestrator_identity.requested_by_current(request, state, tmp_path) is expected, conversation
    assert not orchestrator_identity.requested_by_current({"session_id": "legacy"}, state, tmp_path)
