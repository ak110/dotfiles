from __future__ import annotations

import json
import os
import pathlib
import subprocess

import pytest

from agent_toolkit._atk.loop import children
from agent_toolkit._atk.loop_state import orchestrator_identity, state_file
from agent_toolkit._common import agents_db, plugin_environment, storage_locations
from agent_toolkit._testing import dependency_only_python, subprocess_diagnostics


@pytest.mark.parametrize(
    "args",
    [
        pytest.param(["serve", "versions", "--help"], id="entry"),
    ],
)
def test_rerun_child_loads_agent_toolkit_without_inherited_pythonpath(tmp_path: pathlib.Path, args: list[str]) -> None:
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


@pytest.mark.parametrize(
    ("caller", "running", "arguments", "waits"),
    [
        ("orchestrator", True, [], False),
        ("orchestrator", True, ["--root-session-id", "supervisor"], False),
        ("orchestrator", True, ["--help"], True),
        ("orchestrator", False, [], True),
        ("supervisor", True, [], True),
        ("lane", True, [], True),
    ],
    ids=["オーケストレーター", "ルートの指定", "ヘルプ", "スーパーバイザーの停止中", "スーパーバイザーの待機", "ほかの委譲先"],
)
def test_only_the_orchestrator_of_a_running_supervisor_ends_its_wait_at_once(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caller: str,
    running: bool,
    arguments: list[str],
    waits: bool,
) -> None:
    directory = orchestrator_identity.supervisor_directory()
    directory.mkdir(parents=True)
    (directory / state_file.NAME).write_text(
        json.dumps({"supervisor_id": "supervisor", "orchestrator": "orchestrator"}), encoding="utf-8"
    )
    monkeypatch.setattr(state_file, "is_running", lambda _directory: running)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", caller)
    reruns: list[list[str]] = []
    monkeypatch.setattr(
        orchestrator_identity.subprocess,
        "run",
        lambda command, **_options: reruns.append(command) or subprocess.CompletedProcess(command, 3),
    )
    code = orchestrator_identity.rerun_as_supervisor(["agents", "wait", *arguments])
    if waits:
        assert code == (3 if caller == "orchestrator" else None) and len(reruns) == int(caller == "orchestrator")
        return
    assert code == 0 and not reruns
    answer = json.loads(capsys.readouterr().out)
    assert answer["status"] == "not_waited" and "ターンを終える" in answer["next_action"]
