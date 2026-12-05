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


def _requests() -> list[model.Request]:
    return [request for _path, request in loop_store.Store(loop_store.root()).take_requests()]


def _write_state(*lanes: model.Lane) -> None:
    directory = loop_store.root()
    directory.mkdir(parents=True, exist_ok=True)
    state = model.LoopState(scheduler_id="x", lanes={lane.lane_id: lane for lane in lanes})
    (directory / "state.json").write_text(state.model_dump_json(), encoding="utf-8")


def _lane() -> model.Lane:
    now = time.time()
    return model.Lane(
        lane_id="lane-01",
        uid="lane-01-u",
        repo="r",
        wis=("w.md",),
        phase=model.LanePhase.IMPLEMENTING,
        phase_since=now,
        created_at=now,
    )


def test_operation_subcommands_reach_the_scheduler_in_submission_order(capsys) -> None:
    _write_state(_lane())
    commands = [
        ["selection", "pause", "--wait", "0"],
        ["capacity-cap", "2", "--wait", "0"],
        ["set-priority", "a.md", "urgent", "--reason", "急ぎ", "--wait", "0"],
        ["lane", "abandon", "lane-01", "--uid", "lane-01-u", "--reason", "不要", "--wait", "0"],
        ["abort"],
        ["abort-cancel"],
    ]
    for argv in commands:
        assert _process_loop(capsys, *argv)[0] in (0, None), argv
    taken = _requests()
    assert [request.action.kind if request.action else request.kind for request in taken] == [
        "pause_selection",
        "set_capacity_cap",
        "set_priority",
        "abandon_lane",
        "abort",
        "abort_cancel",
    ]
    assert taken[3].lane == _lane().ref()


@pytest.mark.parametrize(
    ("argv", "problem"),
    [
        (["lane", "pause", "lane-09", "--uid", "lane-01-u"], "稼働中のレーンに無い"),
        (["lane", "abandon", "lane-01", "--uid", "lane-01-u"], "--reasonはabandonの時だけ"),
        (["lane", "pause", "lane-01", "--uid", "lane-01-u", "--text", "x"], "--textはmessageの時だけ"),
        (["lane", "resume", "lane-01", "--uid", "lane-01-u"], "--generationが必須"),
        (["lane", "abandon", "lane-01", "--uid", "lane-02-u", "--reason", "不要"], "合意した時点"),
        (["lane", "message", "lane-01", "--uid", "lane-01-u", "--generation", "1", "--text", "x"], "合意した時点"),
        (["capacity-cap", "0"], "1以上の整数"),
    ],
)
def test_wrong_operation_is_refused_without_a_request(capsys, argv, problem) -> None:
    _write_state(_lane())
    code, output = _process_loop(capsys, *argv)
    assert code == 2 and problem in output and "次の操作" in output
    assert not _requests()


def test_lane_operation_needs_the_uid_agreed_on_and_carries_it(capsys) -> None:
    """レーンの操作は合意の前に確かめたuidを必須とし、要求はその実体と世代を持つ。  pyfltr: allow-comment"""
    _write_state(_lane())
    with pytest.raises(SystemExit) as raised:
        atk.main(["wi", "process-loop", "lane", "pause", "lane-01"])
    assert raised.value.code == 2 and "--uid" in capsys.readouterr().err
    argv = ["lane", "message", "lane-01", "--uid", "lane-01-u", "--generation", "0", "--text", "x", "--wait", "0"]
    assert _process_loop(capsys, *argv)[0] in (0, None)
    loop_store.Store(loop_store.root()).record("run:1", model.RunStarted(scheduler_id="x", pid=1, version="t"))
    assert "（uid lane-01-u、世代 0）" in _status(capsys)[1]
    (taken,) = _requests()
    assert taken.lane == model.LaneRef(uid="lane-01-u", generation=0)


def test_lane_operation_without_a_scheduler_record_is_refused(capsys) -> None:
    code, output = _process_loop(capsys, "lane", "pause", "lane-01", "--uid", "lane-01-u")
    assert code == 2 and "状態を読めない" in output
    assert not _requests()


def test_operation_waits_for_the_response_and_returns_it(capsys, monkeypatch) -> None:
    monkeypatch.setattr(runner, "is_running", lambda _directory: True)
    monkeypatch.setattr(loop_cli, "submit", lambda *_args, **_kwargs: "q1")
    responses = loop_store.root() / "responses"
    responses.mkdir(parents=True)
    result = model.AppliedAction(kind="pause_selection", ok=True, detail="選定を止めた")
    response = model.Response(request_id="q1", at=time.time(), status="handled", text="選定を止めた", actions=(result,))
    (responses / "q1.json").write_text(response.model_dump_json(), encoding="utf-8")
    code, output = _process_loop(capsys, "selection", "pause")
    assert code in (0, None)
    assert json.loads(output) == {
        "request_id": "q1",
        "status": "handled",
        "text": "選定を止めた",
        "actions": [result.model_dump()],
    }


def test_operation_while_stopped_returns_pending_at_once(capsys) -> None:
    started = time.monotonic()
    code, output = _process_loop(capsys, "selection", "resume")
    assert code in (0, None) and time.monotonic() - started < loop_cli.WAIT_SECONDS
    assert json.loads(output)["status"] == "pending"
    assert [request.action for request in _requests()] == [model.ResumeSelection(kind="resume_selection")]
