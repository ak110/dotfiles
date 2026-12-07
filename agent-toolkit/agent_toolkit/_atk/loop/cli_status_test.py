"""`atk wi process-loop status --lanes`で、スーパーバイザーのレーンを他の会話から読む契約。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.loop import cli
from agent_toolkit._common import state_paths


def _run(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    with pytest.raises(SystemExit) as exc_info:
        atk.main(argv)
    captured = capsys.readouterr()
    code = exc_info.value.code
    return (code if isinstance(code, int) else 1), captured.out + captured.err


@pytest.fixture(name="executed")
def _executed(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> list[tuple[list[str], dict[str, str]]]:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / "state")
    executed: list[tuple[list[str], dict[str, str]]] = []

    def fake_run(argv: list[str], *, env: dict[str, str], check: bool) -> Any:
        del check
        executed.append((argv, env))
        return type("Completed", (), {"returncode": 0})()

    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    # 監査役の会話から読む場面にする。オーケストレーターの会話でなくても読める。  pyfltr: allow-comment
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "audit-session")
    return executed


def _write_state(tmp_path: pathlib.Path, state: dict[str, Any]) -> None:
    directory = tmp_path / "state" / "process-loop" / "supervisor"
    directory.mkdir(parents=True)
    (directory / "state.json").write_text(json.dumps(state), encoding="utf-8")


def test_lanes_reads_status_as_the_supervisor_without_pulling(
    executed: list[tuple[list[str], dict[str, str]]], tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_state(tmp_path, {"supervisor_id": "supervisor-1", "orchestrator": "orch-1"})
    code, _ = _run(["wi", "process-loop", "status", "--lanes"], capsys)
    assert code == 0
    assert len(executed) == 1
    argv, env = executed[0]
    assert argv[-1] == "status" and "--pull" not in argv
    assert env["CLAUDE_CODE_SESSION_ID"] == "supervisor-1"


def test_plain_status_does_not_run_atk_status(
    executed: list[tuple[list[str], dict[str, str]]], tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_state(tmp_path, {"supervisor_id": "supervisor-1"})
    assert _run(["wi", "process-loop", "status"], capsys)[0] == 0
    assert executed == []


def test_lanes_without_a_supervisor_fails_instead_of_reading_another_owner(
    executed: list[tuple[list[str], dict[str, str]]], tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_state(tmp_path, {})
    code, output = _run(["wi", "process-loop", "status", "--lanes"], capsys)
    assert code != 0 and "スーパーバイザーの会話ID" in output
    assert executed == []
