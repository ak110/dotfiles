"""作業完了の報告を事後承認型で保存し、通常の質問と保存前の検査を分ける境界を検証する。  pyfltr: allow-comment"""

# pylint: disable=protected-access
import datetime
import os
import pathlib

import pytest

from agent_toolkit._atk.wi import add, batch, frontmatter, layout, sync, uwi_scan
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._testing import git_repository

_REPO = "github.com/test/package"
_REPORT = "# 報告: 処理結果\n\n2026-12-06のpackageの作業結果について、この対応で問題ありませんか？\n\n確認した。"


@pytest.fixture(name="notes")
def _notes(monkeypatch):
    monkeypatch.delenv("AGENT_TOOLKIT_RUN_SKILL_ID", raising=False)
    path = pathlib.Path(os.environ["AGENT_TOOLKIT_PRIVATE_NOTES"])
    git_repository.init_repository(path)
    return path


def _save(notes, body, *, source="process-wi", scope=None, question_type="post-approval"):
    return add.add_entries(
        notes,
        messages=[body],
        target_repo=_REPO,
        source=source,
        now=datetime.datetime.now(datetime.UTC),
        storage=sync.Storage(local_only=True),
        entry_type="uwi",
        scope=scope,
        question_type=question_type,
    )


def test_manual_work_report_waits_for_post_approval_without_grounds(notes):
    (name,) = _save(notes, _REPORT)

    (path,) = layout.iter_entry_paths(notes)
    text = path.read_text(encoding="utf-8")
    parsed = frontmatter.parse_frontmatter(text)
    assert parsed is not None and path.name == name
    assert layout.entry_state_of(path, text) == "inbox"
    assert parsed[0]["question_type"] == "post-approval" and "run_skill_report" not in parsed[0]
    assert uwi_scan.answer_label(text) == "unanswered"


@pytest.mark.parametrize("source", ["process-wi", "run-skill"])
def test_ordinary_post_approval_question_still_requires_grounds(notes, monkeypatch, source):
    monkeypatch.setenv("AGENT_TOOLKIT_RUN_SKILL_ID", "run-1")
    with pytest.raises(WebInputError, match="判断材料"):
        _save(notes, "# 一覧の並びを変えた\n\n一覧の並びを変えた対応で問題ありませんか？", source=source)


def test_retrospective_work_report_keeps_handoff_check(notes, capsys):
    body = _REPORT + "\n\n- 未確定: 再現しない; 検証の引き継ぎ: "
    _save(notes, body, scope="agent-toolkit:review-session batch")
    assert "引き継ぎ" in capsys.readouterr().err


def test_queue_intake_checks_destination_of_work_reports(notes, monkeypatch):
    checked: list[tuple[object, object]] = []

    def record(_notes, reports, **_kwargs):
        checked.extend(reports)
        raise WebInputError("保存先の検査", next_action="試験")

    monkeypatch.setattr(batch, "validate_report_destination", record)
    header = "target_repo: example.invalid/owner/repo\ntype: uwi\nstate: inbox\nsource: run-skill\nquestion_type: post-approval"
    texts = [
        f"### report.md [inbox]\n---\n{header}\n---\n\n## 質問\n\n{_REPORT}\n\n",
        f"### question.md [inbox]\n---\n{header}\n---\n\n## 質問\n\n# 並び\n\n並びはこれでよいですか？\n\n",
    ]
    with pytest.raises(WebInputError, match="保存先の検査"):
        batch._parse_batch_entries(notes, texts)
    assert checked == [("run-skill", "example.invalid/owner/repo")]
