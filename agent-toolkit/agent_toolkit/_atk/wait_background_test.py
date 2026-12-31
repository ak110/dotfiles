from __future__ import annotations

import json
import pathlib

import pytest

from agent_toolkit import atk
from agent_toolkit._common import wait_schedule


def _run(argv: list[str], home: pathlib.Path) -> int:
    with pytest.raises(SystemExit) as exc_info:
        atk.main(["wait-background", *argv], home=home)
    assert isinstance(exc_info.value.code, int)
    return exc_info.value.code


def test_returns_exit_code_of_finished_output(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    running = tmp_path / "running.output"
    running.write_text("still running\n", encoding="utf-8")
    finished = tmp_path / "finished.output"
    finished.write_text("tick\n\n[exited with code 3]\n", encoding="utf-8")

    assert _run(["--timeout", "5", str(running), str(finished)], tmp_path) == 0

    assert json.loads(capsys.readouterr().out) == {"output_file": str(finished), "exit_code": 3}


def test_reports_output_stopped_by_the_host(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    stopped = tmp_path / "stopped.output"
    stopped.write_text("tick\n\n[killed]\n", encoding="utf-8")

    assert _run(["--timeout", "0", str(stopped)], tmp_path) == 0

    assert json.loads(capsys.readouterr().out) == {"output_file": str(stopped), "exit_code": None, "killed": True}


def test_times_out_with_code_3_while_output_runs(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    running = tmp_path / "running.output"
    running.write_text("[exited with code 0] is quoted in the middle\nstill running\n", encoding="utf-8")

    assert _run(["--timeout", "0", str(running)], tmp_path) == 3

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("失敗: 待機時間が終了した")


def test_timeout_is_capped_by_agents_wait_limit(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wait_schedule, "get_cli_wait_timeout", lambda _bucket: 0.0)

    assert _run(["--timeout", "3600"], tmp_path) == 3


@pytest.mark.parametrize("argv", [["relative.output"], ["--timeout", "nan"], ["--timeout", "-1"]])
def test_rejects_invalid_arguments(tmp_path: pathlib.Path, argv: list[str]) -> None:
    assert _run(argv, tmp_path) == 2
