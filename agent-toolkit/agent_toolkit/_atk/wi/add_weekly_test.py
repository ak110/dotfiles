import datetime
import json
import os
import pathlib

import pytest

from agent_toolkit._atk import weekly_schedule
from agent_toolkit._atk.wi import add, frontmatter, layout, sync
from agent_toolkit._atk.wi.constants import POST_APPROVAL_CHOICES
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import mcp_environment, session_review
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.wi_bodies import UWI_DECISION_FIELDS, question_message

_REPO = "github.com/test/package"
_STORAGE = sync.Storage(local_only=True)


@pytest.fixture(name="notes")
def _notes():
    path = pathlib.Path(os.environ["AGENT_TOOLKIT_PRIVATE_NOTES"])
    git_repository.init_repository(path)
    return path


def _saved(notes):
    result = {}
    for path in layout.iter_entry_paths(notes):
        parsed = frontmatter.parse_frontmatter(path.read_text(encoding="utf-8"))
        assert parsed is not None
        result[path.name] = parsed
    return result


def _add(notes, messages, **kwargs):
    return add.add_entries(
        notes,
        messages=messages,
        target_repo=_REPO,
        now=datetime.datetime.now(datetime.UTC),
        storage=_STORAGE,
        **kwargs,
    )


@pytest.mark.parametrize(
    ("question_type", "report", "scope", "expected"),
    [
        ("choice", False, session_review.RESEARCH_SCOPE, False),
        ("post-approval", True, session_review.RESEARCH_SCOPE, True),
        ("post-approval", False, session_review.RESEARCH_SCOPE, False),
        ("post-approval", True, "review-session research", True),
    ],
)
def test_weekly_result_uwi_records_slot(notes, monkeypatch, question_type, report, scope, expected):
    monkeypatch.setenv("AGENT_TOOLKIT_RUN_SKILL_ID", "run-1")
    monkeypatch.setenv(session_review.WEEKLY_SLOT_ENV, "research@2026-11-22")
    labels = ("推奨の提案を全て採用", "回答欄に書いた提案IDだけ採用", "全て見送る")
    message = (
        f"---\nrun_skill_report: true\n---\n# 提案一覧\n\n提案\n\n## 判断材料\n\n{UWI_DECISION_FIELDS}"
        if report
        else question_message(
            "提案をどう扱いますか？",
            labels if question_type == "choice" else POST_APPROVAL_CHOICES,
            title="提案一覧",
            body="提案",
        )
    )
    names = _add(notes, [message], source="run-skill", entry_type="uwi", scope=scope, question_type=question_type)
    data, _body = _saved(notes)[names[0]]
    assert (data.get("weekly_slot") == "research@2026-11-22") is expected
    assert (data.get("run_skill_run_id") == "run-1") is (expected or report)


def test_failure_report_from_launcher_has_no_slot(notes, monkeypatch):
    monkeypatch.delenv(session_review.WEEKLY_SLOT_ENV, raising=False)
    names = _add(
        notes,
        ["---\nrun_skill_report: true\n---\n# 報告: 振り返りの起動が失敗した\n\n失敗した"],
        source="run-skill",
        entry_type="uwi",
        scope=session_review.RESEARCH_SCOPE,
        question_type="post-approval",
    )
    assert "weekly_slot" not in _saved(notes)[names[0]][0]


def test_selected_proposals_are_registered_once(notes, monkeypatch):
    warnings = []
    monkeypatch.setattr(add._outcome, "report_warning", lambda message, **_kwargs: warnings.append(message))  # noqa: SLF001
    answer = {"selected": ["P2", "P3"]}
    proposals = {
        proposal: (
            f"---\nproposal_id: research@2026-11-22/{proposal}\n---\n# 提案{proposal}\n\n"
            "## 反映内容と反映先\n\n提案の内容を反映する。\n"
        )
        for proposal in ("P1", "P2", "P3")
    }
    first = _add(notes, [proposals["P2"]], source="add-awi-by-user")
    assert len(first) == 1
    resumed = _add(notes, [proposals[proposal] for proposal in answer["selected"]], source="add-awi-by-user")
    assert len(resumed) == 1
    again = _add(notes, [proposals[proposal] for proposal in answer["selected"]], source="add-awi-by-user")
    assert again == []
    ids = sorted(data["proposal_id"] for data, _body in _saved(notes).values())
    assert ids == ["research@2026-11-22/P2", "research@2026-11-22/P3"]
    assert len(warnings) == 3


def test_different_drafts_with_same_proposal_id_are_rejected_before_saving(notes):
    draft = "---\nproposal_id: research@2026-11-22/P1\n---\n# 提案{}\n\n## 反映内容と反映先\n\n提案の内容を反映する。\n"
    with pytest.raises(WebInputError, match="proposal_idが重複"):
        _add(notes, [draft.format("A"), draft.format("B")], source="add-awi-by-user")
    assert not _saved(notes)


@pytest.mark.parametrize("scope", ["agent-toolkit:review-session architecture", None])
@pytest.mark.parametrize("source", ["run-skill", "agent", None])
@pytest.mark.parametrize("question_type", ["post-approval", "report"])
def test_weekly_report_completes_slot_however_its_origin_is_written(notes, monkeypatch, scope, source, question_type):
    """起動単位や`source`の書き方によらず、週次の実行が保存した報告で回を完了する。  pyfltr: allow-comment"""
    slot = "architecture@2026-11-22"
    monkeypatch.setenv("AGENT_TOOLKIT_RUN_SKILL_ID", "run-1")
    monkeypatch.setenv(session_review.WEEKLY_SLOT_ENV, slot)
    monkeypatch.setenv(
        mcp_environment.SESSION_START_INPUT_ENV,
        json.dumps({"source": "run-skill", "skill": "agent-toolkit:review-session", "arguments": "architecture"}),
    )
    names = _add(
        notes,
        ["# 報告: 設計の点検の結果\n\n点検した範囲。"],
        source=source,
        entry_type="uwi",
        scope=scope,
        question_type=question_type,
    )
    data, _body = _saved(notes)[names[0]]
    assert (data["source"], data["scope"], data["weekly_slot"]) == (
        "run-skill",
        "agent-toolkit:review-session architecture",
        slot,
    )
    assert weekly_schedule.completed_slot("architecture", datetime.date(2026, 11, 22))


@pytest.mark.parametrize("source", ["run-skill", "session-review", None])
def test_question_saved_before_the_report_does_not_complete_the_slot(notes, monkeypatch, source):
    """報告の前に保存する質問だけで回を完了とすると、その後に止まった時に報告が失われる。  pyfltr: allow-comment"""
    monkeypatch.setenv("AGENT_TOOLKIT_RUN_SKILL_ID", "run-1")
    monkeypatch.setenv(session_review.WEEKLY_SLOT_ENV, "architecture@2026-11-22")
    monkeypatch.setenv(
        mcp_environment.SESSION_START_INPUT_ENV,
        json.dumps({"source": "run-skill", "skill": "agent-toolkit:review-session", "arguments": "architecture"}),
    )
    question = question_message(
        "記録のない変更を残しますか？", ("全部残す", "回答欄に書いたものを戻す"), title="変更", body="一覧"
    )
    _add(notes, [question], source=source, entry_type="uwi", question_type="choice")
    assert not weekly_schedule.completed_slot("architecture", datetime.date(2026, 11, 22))
    assert add.check_run_report_sync(notes, run_id="run-1", local_only=True) is not None
    _add(notes, ["# 報告: 設計の点検の結果\n\n点検した範囲。"], source=source, entry_type="uwi", question_type="post-approval")
    assert weekly_schedule.completed_slot("architecture", datetime.date(2026, 11, 22))
    assert add.check_run_report_sync(notes, run_id="run-1", local_only=True) is None


def test_scope_is_not_filled_outside_run_skill_results(notes, monkeypatch):
    monkeypatch.setenv("AGENT_TOOLKIT_RUN_SKILL_ID", "run-1")
    monkeypatch.setenv(mcp_environment.SESSION_START_INPUT_ENV, json.dumps({"source": "run-skill", "skill": "my-skill"}))
    names = _add(
        notes, ["# 報告: 別の工程の結果\n\n本文。"], source="process-wi", entry_type="uwi", question_type="post-approval"
    )
    assert "scope" not in _saved(notes)[names[0]][0]
