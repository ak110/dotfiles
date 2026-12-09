"""オーケストレーターの呼び出しを実行し直す子を、起動部分と同じ環境から実際に起動して確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess

import pytest

from agent_toolkit._atk.loop import children
from agent_toolkit._common import plugin_environment, storage_locations
from agent_toolkit._testing import dependency_only_python


@pytest.mark.parametrize(
    "args",
    [
        pytest.param(["serve", "versions", "--help"], id="entry"),
        pytest.param(["wi", "process-loop", "exec", "--", "serve", "versions", "--help"], id="exec"),
    ],
)
def test_rerun_child_loads_agent_toolkit_without_inherited_pythonpath(tmp_path: pathlib.Path, args: list[str]) -> None:
    """今のオーケストレーターの呼び出しを実行し直す子が、配布rootの`PYTHONPATH`を持たない入口からも起動できる。

    起動部分（`launch.py`とatk-launcher）は`direct_environment`の環境で`atk.py`を起動し、入口はその`PYTHONPATH`を戻してから
    実行し直す。作業ディレクトリは配布rootの外にする。  pyfltr: allow-comment
    """
    python = dependency_only_python.create(tmp_path / "environment")
    storage = tmp_path / "storage"
    supervisor = storage / "state" / "agent-toolkit" / "process-loop" / "supervisor"
    supervisor.mkdir(parents=True)
    (supervisor / "state.json").write_text(
        json.dumps({"orchestrator": "orchestrator-1", "supervisor_id": "supervisor-1"}), encoding="utf-8"
    )
    caller = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    caller[storage_locations.STORAGE_ROOT_ENV] = str(storage)
    caller["CLAUDE_CODE_SESSION_ID"] = "orchestrator-1"
    env = plugin_environment.direct_environment(children.PLUGIN_ROOT, caller, selected=tmp_path / "environment")
    work = tmp_path / "work"
    work.mkdir()

    result = subprocess.run(
        [str(python), str(children.PLUGIN_ROOT / "agent_toolkit" / "atk.py"), *args],
        env=env,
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
