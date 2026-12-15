"""オーケストレーターの呼び出しを実行し直す子を、起動部分と同じ環境から実際に起動して確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import os
import pathlib

import pytest

from agent_toolkit._atk.loop import children
from agent_toolkit._common import plugin_environment, storage_locations
from agent_toolkit._testing import dependency_only_python, subprocess_diagnostics


@pytest.mark.parametrize(
    "args",
    [
        pytest.param(["serve", "versions", "--help"], id="entry"),
        pytest.param(["wi", "process-loop", "exec", "--", "serve", "versions", "--help"], id="exec"),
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
