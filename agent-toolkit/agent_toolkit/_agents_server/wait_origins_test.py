"""会話の結果が待機と別の書込主体に載った時の0件の判定値と、書込主体を指定した待機による回収を検証する。

pyfltr: allow-comment
"""

import json
import pathlib

import pytest

from agent_toolkit._agents_server import agents_wait, shared_layout, wait_journal, wait_origins, wait_targets
from agent_toolkit._testing.agents_wait_support import _short_wait as _short_wait

_ROOT = "supervisor-session"
_HOST_WRITER = f"{_ROOT}.json"


def _strand_result(tmp_path: pathlib.Path) -> pathlib.Path:
    """会話の状態が`root.json`ではなく`<会話ID>.json`の書込主体で書かれ、担当の結果がそこへ残った状態を作る。

    pyfltr: allow-comment
    """
    status = shared_layout.status_directory(_ROOT, tmp_path)
    status.mkdir(parents=True)
    (status / "root.json").write_text(json.dumps({"version": 1, "sessions": []}), encoding="utf-8")
    results = shared_layout.results_directory(_ROOT, tmp_path)
    results.mkdir()
    result = results / "worker-session.json"
    result.write_text(
        json.dumps({"status": "completed", "agent_message": "計画を作った", "owner_status_file": _HOST_WRITER}),
        encoding="utf-8",
    )
    return result


def test_root_writer_wait_reports_results_left_for_another_writer_when_it_finds_no_target(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """既定の書込主体の待機は0件で終わり、判定値に他の書込主体へ残る結果の件数と管理領域を出す。  pyfltr: allow-comment"""
    result = _strand_result(tmp_path)

    code = agents_wait.wait_for_result(
        environment={"CLAUDE_CODE_SESSION_ID": _ROOT, "AGENT_TOOLKIT_AGENTS_SERVICE_SCOPE": "normal"}, state_root=tmp_path
    )

    assert code == 10
    err = capsys.readouterr().err
    assert "待機対象の登録が0件" in err
    line = next(row for row in err.splitlines() if "判定値:" in row)
    assert f"root={_ROOT} writer=root.json recipient={_ROOT}" in line
    assert "status_sessions=0 results=0 registered=0 transferred=0" in line
    assert f"other_writer_results={_HOST_WRITER}:1" in line
    assert "scope=normal" in line
    assert result.exists(), "既定の書込主体の待機は他の書込主体の結果を回収しない"


def test_host_writer_wait_collects_the_result_once_for_the_same_recipient(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """書込主体を指定した待機は結果を宛先の会話IDで1回だけ案内し、既定の待機とも重ねない。  pyfltr: allow-comment"""
    result = _strand_result(tmp_path)
    host = {"CLAUDE_CODE_SESSION_ID": _ROOT, "AGENT_TOOLKIT_STATUS_HOST_SESSION": _ROOT}
    assert wait_origins.writer_backlog(_ROOT, _HOST_WRITER, tmp_path) == ("result:worker-session",)
    assert wait_origins.writer_backlog(_ROOT, "root.json", tmp_path) == ()

    assert agents_wait.wait_for_result(environment=host, state_root=tmp_path) == 0

    row = json.loads(capsys.readouterr().out)
    assert row["session_id"] == "worker-session" and row["status"] == "completed"
    assert not result.exists()
    journal = wait_journal.entries(wait_journal.journal_path(_ROOT, tmp_path))
    assert [(entry["row"]["session_id"], entry["recipient"]) for entry in journal] == [("worker-session", _ROOT)]
    assert wait_origins.writer_backlog(_ROOT, _HOST_WRITER, tmp_path) == ()
    # 回収した後はどちらの書込主体の待機も同じ終了を案内し直さない。  # pyfltr: allow-comment
    assert agents_wait.wait_for_result(environment=host, state_root=tmp_path) == 10
    assert agents_wait.wait_for_result(environment={"CLAUDE_CODE_SESSION_ID": _ROOT}, state_root=tmp_path) == 10
    assert len(wait_journal.entries(wait_journal.journal_path(_ROOT, tmp_path))) == 1


def test_backlog_lists_registrations_and_sessions_of_the_writer(tmp_path: pathlib.Path) -> None:
    """書込主体の状態ファイルのsessionと待機対象の登録も待機の材料に数える。  pyfltr: allow-comment"""
    status = shared_layout.status_directory(_ROOT, tmp_path)
    status.mkdir(parents=True)
    (status / _HOST_WRITER).write_text(
        json.dumps({"version": 1, "sessions": [{"session_id": "running-session"}]}), encoding="utf-8"
    )
    wait_targets.retain_wait_targets(_ROOT, _HOST_WRITER, ["registered-session"], tmp_path)

    assert wait_origins.writer_backlog(_ROOT, _HOST_WRITER, tmp_path) == (
        "registered:registered-session",
        "status:running-session",
    )


def test_absent_diagnostics_report_the_values_used_by_the_decision_not_a_later_read(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """0件と判定した後に状態が書かれても、判定値は判定に使った値を出し、判定後に読んだ値は補足として分ける。

    2026-12-11の実行レビューで、判定の後に状態を読み直したため、判定に使っていないsessionの件数を判定値として記録した。
    pyfltr: allow-comment
    """
    _strand_result(tmp_path)
    original = agents_wait._Route.absent  # noqa: SLF001

    def write_after_decision(route: agents_wait._Route, interrupted: list) -> int:  # noqa: SLF001
        route.own_status_path.write_text(
            json.dumps({"version": 1, "sessions": [{"session_id": "late-session"}]}), encoding="utf-8"
        )
        return original(route, interrupted)

    monkeypatch.setattr(agents_wait._Route, "absent", write_after_decision)  # noqa: SLF001

    assert agents_wait.wait_for_result(environment={"CLAUDE_CODE_SESSION_ID": _ROOT}, state_root=tmp_path) == 10

    line = next(row for row in capsys.readouterr().err.splitlines() if "判定値:" in row)
    assert "status_sessions=0 results=0 registered=0 transferred=0" in line
    assert f"判定後に読んだ補足: other_writer_results={_HOST_WRITER}:1" in line


@pytest.mark.parametrize(
    ("content", "expected"),
    [(None, "不在"), ("{", "読めない(JSONDecodeError)"), ('{"version": 2, "sessions": []}', "読めない(形式が不正)")],
    ids=["absent", "broken", "other-format"],
)
def test_decision_counts_tell_an_absent_status_file_from_a_broken_one(
    tmp_path: pathlib.Path, content: str | None, expected: str
) -> None:
    status = shared_layout.status_directory(_ROOT, tmp_path)
    status.mkdir(parents=True)
    path = status / "root.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    memo = wait_origins.Memo()

    wait_origins.target_origins(
        path,
        shared_layout.results_directory(_ROOT, tmp_path),
        _ROOT,
        "root.json",
        tmp_path,
        recipient_session_id=_ROOT,
        memo=memo,
    )

    assert memo.counts is not None
    line = wait_origins.absent_diagnostics(_ROOT, "root.json", _ROOT, tmp_path, "normal", memo.counts)
    assert f"status_sessions={expected} results=0" in line
