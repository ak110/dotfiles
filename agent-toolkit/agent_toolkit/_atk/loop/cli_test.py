"""`atk wi process-loop decision-submit`の公開の入出力を検証する。  pyfltr: allow-comment"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import time

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.loop import cli as loop_cli
from agent_toolkit._atk.loop import judgments, model, runner
from agent_toolkit._atk.loop import store as loop_store
from agent_toolkit._common import process_identity
from agent_toolkit._testing import loop_support


def _submit(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    with pytest.raises(SystemExit) as raised:
        atk.main(["wi", "process-loop", "decision-submit", *argv])
    captured = capsys.readouterr()
    assert isinstance(raised.value.code, int)
    return raised.value.code, captured.out, captured.err


@pytest.fixture(name="judgment_id")
def _judgment_id() -> str:
    judgments.write_input(
        model.EscalateInput(
            judgment_id="escalate-lane-02-1",
            kind="escalate",
            created_at=time.time(),
            problem=model.EscalateProblem(kind="launch_failed", lane_id="lane-02", detail="起動に2回失敗", attempts=2),
            state=loop_support.summary(),
        )
    )
    return "escalate-lane-02-1"


def test_schema_shows_input_and_result_shape(capsys, judgment_id) -> None:
    code, out, _err = _submit(capsys, "--judgment", judgment_id, "--schema")
    shown = json.loads(out)
    assert code == 0
    assert shown["kind"] == "escalate" and shown["input"] == str(judgments.input_path(judgment_id))
    assert set(shown["result_schema"]["properties"]) == {"action", "question", "reason"}


def test_wrong_shape_returns_each_problem_and_correction_is_saved(capsys, tmp_path, judgment_id, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_RUN_SKILL_ID", "f" * 32)
    wrong = tmp_path / "wrong.json"
    wrong.write_text(json.dumps({"action": "later", "reason": ""}), encoding="utf-8")
    code, out, err = _submit(capsys, "--judgment", judgment_id, "--file", str(wrong))
    assert code == 1 and not out
    assert "失敗: escalateの結果の形が誤り" in err
    assert "- action: Input should be 'retry', 'abandon_lane' or 'ask_user'" in err
    assert "- reason: String should have at least 1 character" in err
    assert "--schema" in err

    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"action": "retry", "reason": "一時的な失敗"})))
    code, out, err = _submit(capsys, "--judgment", judgment_id, "--file", "-")
    assert code == 0, err
    assert json.loads(out) == {"judgment_id": judgment_id, "result": str(judgments.result_path(judgment_id))}
    saved = judgments.read_result(judgment_id, run_id="f" * 32)
    assert isinstance(saved, model.EscalateResult) and saved.action == "retry"


def test_judgment_session_cannot_submit_for_another_judgment(capsys, judgment_id, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_LOOP_JUDGMENT", "accept-lane-01-1")
    code, _out, err = _submit(capsys, "--judgment", judgment_id, "--schema")
    assert code == 2 and "この会話が担当する判断はaccept-lane-01-1" in err


def test_unreadable_input_file_points_to_file_option(capsys, tmp_path, judgment_id) -> None:
    code, out, err = _submit(capsys, "--judgment", judgment_id, "--file", str(tmp_path / "missing.json"))
    assert code == 1 and not out
    assert "結果のファイルを読めない" in err and "--fileへ実在するファイルを指定する" in err


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="ディレクトリの書込み権限で保存の失敗を作る")
def test_save_failure_names_result_path_not_input_file(capsys, judgment_id, monkeypatch) -> None:
    directory = judgments.result_path(judgment_id).parent
    directory.chmod(0o500)
    try:
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"action": "retry", "reason": "一時的な失敗"})))
        code, out, err = _submit(capsys, "--judgment", judgment_id, "--file", "-")
    finally:
        directory.chmod(0o700)
    assert code == 1 and not out
    assert f"判断{judgment_id}の結果を保存できない（{judgments.result_path(judgment_id)}）" in err
    assert "保存先の権限と空き容量を確かめ" in err
    assert "--fileへ実在する" not in err


def _status(capsys: pytest.CaptureFixture[str]) -> tuple[int | str | None, str]:
    with pytest.raises(SystemExit) as raised:
        atk.main(["wi", "process-loop", "status"])
    return raised.value.code, capsys.readouterr().out


def _heartbeat(identity: process_identity.ProcessIdentity | None) -> None:
    assert identity is not None
    loop_store.write_heartbeat(
        loop_store.root(), pid=identity.pid, process=identity.payload(), cycle_at=time.time(), version="t"
    )


def test_status_reads_liveness_without_taking_the_run_lock(capsys) -> None:
    store = loop_store.Store(loop_store.root())
    store.record("run:1", model.RunStarted(scheduler_id="s", pid=1, version="t"))
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    exited = process_identity.ProcessIdentity.of(child.pid)
    child.kill()
    child.wait()
    _heartbeat(exited)
    code, out = _status(capsys)
    assert code in (0, None) and "常駐スケジューラー: 停止" in out
    assert not runner.lock_path(loop_store.root()).exists()
    _heartbeat(process_identity.ProcessIdentity.of(os.getpid()))
    assert "常駐スケジューラー: 稼働中" in _status(capsys)[1]


def test_unreadable_scheduler_record_still_shows_the_rest_of_the_status(capsys) -> None:
    directory = loop_store.root()
    directory.mkdir(parents=True)
    (directory / "events.jsonl").write_text('{"seq": 1}\n', encoding="utf-8")
    code, out = _status(capsys)
    assert code in (0, None)
    assert "常駐スケジューラーの記録を読めない" in out


def _process_loop(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int | str | None, str]:
    with pytest.raises(SystemExit) as raised:
        atk.main(["wi", "process-loop", *argv])
    captured = capsys.readouterr()
    return raised.value.code, captured.out + captured.err


def _human(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(loop_cli.environment, "is_agent_environment", lambda *_args: False)
    monkeypatch.setattr(loop_cli.environment, "is_human_terminal", lambda *_args: True)


def test_cli_requests_reach_the_scheduler_as_cli_channel_in_submission_order(capsys, monkeypatch) -> None:
    _human(monkeypatch)
    monkeypatch.setattr(runner, "run", lambda *, once: 0)
    assert _process_loop(capsys, "run", "--comment", "dotfilesのWIを先に", "--urgent")[0] in (0, None)
    assert _process_loop(capsys, "abort")[0] in (0, None)
    assert _process_loop(capsys, "abort-cancel")[0] in (0, None)
    taken = [request for _path, request in loop_store.Store(loop_store.root()).take_requests()]
    assert [(request.kind, request.channel, request.origin) for request in taken] == [
        ("comment", "cli", "user"),
        ("abort", "cli", "user"),
        ("abort_cancel", "cli", "user"),
    ]
    assert taken[0].body == "dotfilesのWIを先に" and taken[0].urgent


def test_restarted_run_does_not_place_the_start_comment_again(capsys, monkeypatch) -> None:
    _human(monkeypatch)
    started: list[bool] = []
    monkeypatch.setattr(runner, "run", lambda *, once: started.append(once) or 0)
    monkeypatch.setenv(runner.RESTARTED_ENV, json.dumps({"from": "a", "to": "b"}))
    assert _process_loop(capsys, "run", "--once", "--comment", "指示")[0] in (0, None)
    assert started == [True]
    assert not loop_store.Store(loop_store.root()).take_requests()


@pytest.mark.parametrize("argv", [["--urgent"], ["--comment", " "]])
def test_run_rejects_urgent_without_comment_and_an_empty_comment(capsys, monkeypatch, argv) -> None:
    _human(monkeypatch)
    monkeypatch.setattr(runner, "run", lambda *, once: pytest.fail("起動しない"))
    code, output = _process_loop(capsys, "run", *argv)
    assert code == 2 and "次の操作" in output


def test_comment_from_an_agent_is_not_recorded_as_the_user(capsys, monkeypatch) -> None:
    monkeypatch.setattr(loop_cli.environment, "is_agent_environment", lambda *_args: True)
    monkeypatch.setattr(runner, "run", lambda *, once: pytest.fail("起動しない"))
    code, output = _process_loop(capsys, "run", "--comment", "指示")
    assert code == 2 and "対話端末" in output
    assert not loop_store.Store(loop_store.root()).take_requests()
