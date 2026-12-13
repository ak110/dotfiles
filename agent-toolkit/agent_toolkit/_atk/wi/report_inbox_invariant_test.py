# pylint: disable=protected-access
"""ユーザーの確認を待つinboxの報告が、自動処理の作業や回答待ちに入らないことを確かめる。  pyfltr: allow-comment

報告はユーザーが確認するまでinboxに残る。選定・回答済みUWIの候補・未回答の集計・待ち対象・依存の解除の
どれかが報告を未回答の質問や回答済みの項目と同じに扱うと、回答の来ない待ちや誤った着手が起きる。
終了判定の確認待ちに報告を使えないことは`_hooks/termination_evidence_decisions_test.py`が確かめる。
"""

import argparse
import pathlib

import pytest

from agent_toolkit._atk import decision_signal
from agent_toolkit._atk.loop import snapshot as loop_snapshot
from agent_toolkit._atk.wi import filters, uwi_scan, wait

_REPO = "github.com/example/project"
_SESSION = "report-session"
_REPORT = "20261213-000000-001.md"
_QUESTION = "20261213-000000-002.md"
_DEPENDENT = "20261213-000000-003.md"
_PLAIN = "20261213-000000-004.md"


def _write(notes: pathlib.Path, name: str, frontmatter: str, body: str) -> pathlib.Path:
    path = notes / name[:4] / name[4:6] / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\ntarget_repo: {_REPO}\n{frontmatter}---\n\n{body}\n", encoding="utf-8")
    return path


@pytest.fixture(name="notes")
def _notes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    notes = tmp_path / "private-notes"
    _write(
        notes,
        _REPORT,
        f"type: uwi\nstate: inbox\nquestion_type: report\nsubmitter_session: {_SESSION}\n",
        "# 報告: 表示名を短くしました\n\n一覧の表示名を短くした。",
    )
    _write(
        notes,
        _QUESTION,
        f"type: uwi\nstate: inbox\nquestion_type: yes-no\nsubmitter_session: {_SESSION}\n",
        "## 質問\n\n表示名を短くしますか？\n\n## 回答\n\n<!-- ユーザーはこの行以降に回答を追記する -->\n",
    )
    _write(notes, _DEPENDENT, f"type: awi\nstate: inbox\ndepends_on:\n- {_REPORT}\n", "# 報告に依存するAWI")
    _write(notes, _PLAIN, "type: awi\nstate: inbox\n", "# 依存の無いAWI")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", _SESSION)
    return notes


def test_process_loop_does_not_select_or_count_inbox_report(notes: pathlib.Path) -> None:
    queue = loop_snapshot._scan_queue(notes, 0.0, loop_snapshot._scan_entries(notes))
    assert queue is not None
    assert queue["ready"] == 1
    assert queue["unanswered_uwi"] == 1
    report_text = (notes / "2026" / "12" / _REPORT).read_text(encoding="utf-8")
    assert not filters.answered_matches("uwi", report_text, ["no"])
    assert not filters.answered_matches("uwi", report_text, ["yes"])


def test_inbox_report_is_not_a_wait_target(
    notes: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert [entry.filename for entry in uwi_scan.scan_active_uwis(notes, _REPO).entries] == [_QUESTION]

    def unexpected(_notes: pathlib.Path) -> pathlib.Path:
        raise AssertionError("報告の指定で待機を始めた")

    monkeypatch.setattr(wait, "index_path", unexpected)
    args = argparse.Namespace(uwi=[_QUESTION, _REPORT], new_since=None, target_repo=None, timeout=600)
    assert wait.cmd_wait(args, notes) == 2
    error = capsys.readouterr().err
    assert f"{_REPORT}は回答を求めない報告" in error
    assert _QUESTION not in error


def test_decision_signal_rejects_report(
    tmp_path: pathlib.Path, notes: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    del notes
    target = str(tmp_path / "names.md")
    assert decision_signal.main(["pending", "--subject", "表示名", "--target", target, "--uwi", _REPORT]) == 2
    assert "回答を求めない報告" in capsys.readouterr().err
    assert decision_signal.main(["pending", "--subject", "表示名", "--target", target, "--uwi", _QUESTION]) == 0
