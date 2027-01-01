import pathlib

import pytest
import session_evidence_candidates_wi as candidates_wi
from agent_toolkit._atk.wi import uwi_thread
from session_evidence_extract import _CollectedRecord, _Record


@pytest.mark.parametrize(
    ("question", "report"),
    [
        ("2026-10-06のrepoの作業結果について、この対応で問題ありませんか？", True),
        ("2026年10月6日のrepoの作業結果と振り返りについて、この対応で問題ありませんか？", True),
        ("2026-12-07の振り返り（バッチ）（dotfiles）の結果について、この対応で問題ありませんか？", True),
        ("2026-12-07の週次の外部情報の調査（dotfiles）の結果について、この対応で問題ありませんか？", True),
        ("この作業の結果について、この対応で問題ありませんか？", False),
        ("この変更を公開してよいですか？", False),
    ],
)
def test_report_question_matches_old_and_new_forms(question, report):
    assert (candidates_wi._REPORT_UWI_QUESTION.search(question) is not None) is report  # noqa: SLF001


def _bash_record(command: str) -> list[_CollectedRecord]:
    entry = {
        "type": "assistant",
        "timestamp": "2026-12-27T07:00:00Z",
        "message": {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": "call_1", "name": "Bash", "input": {"command": command}}],
        },
    }
    return [
        _CollectedRecord(
            record_id="rec",
            path=pathlib.Path("rec.jsonl"),
            runtime="claude",
            source_record=None,
            source_line=None,
            agent_type=None,
            role="main",
            records=[_Record(line=1, text="", entry=entry)],
        )
    ]


def _write_thread_uwi(
    root: pathlib.Path,
    filename: str,
    *,
    submitter: str,
    question_type: str,
    posts: tuple[uwi_thread.Post, ...],
) -> None:
    path = root / "2026" / "12" / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    thread = uwi_thread.Thread(title="確認事項", posts=posts)
    front = (
        f"---\ntype: uwi\nstate: adopted\ntarget_repo: github.com/example/repo\n"
        f"question_type: {question_type}\nsubmitter_session: {submitter}\n---\n"
    )
    path.write_text(front + thread.render(), encoding="utf-8")


def test_reply_session_and_report_user_reply_include_full_thread(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(candidates_wi._uwi_scan, "private_notes_root", lambda: tmp_path)  # noqa: SLF001
    _write_thread_uwi(
        tmp_path,
        "20261227-100000-001.md",
        submitter="other-session",
        question_type="choice",
        posts=(
            uwi_thread.Post(
                id="p1",
                author="agent",
                kind="question",
                at="2026-12-27T10:00:00+09:00",
                question="案Aにしますか？",
                choices=(uwi_thread.Choice("進める"),),
                body="背景の説明",
            ),
            uwi_thread.Post(id="p2", author="user", kind="answer", at="2026-12-27T10:05:00+09:00", body="条件を変えて進めて"),
            uwi_thread.Post(id="p3", author="agent", kind="reply", at="2026-12-27T10:10:00+09:00", body="条件を変更します"),
        ),
    )
    _write_thread_uwi(
        tmp_path,
        "20261227-100000-002.md",
        submitter="report-session",
        question_type="report",
        posts=(
            uwi_thread.Post(id="r1", author="agent", kind="report", at="2026-12-27T10:00:00+09:00", body="作業報告本文"),
            uwi_thread.Post(id="r2", author="user", kind="answer", at="2026-12-27T10:20:00+09:00", body="ここも直してほしい"),
        ),
    )
    _write_thread_uwi(
        tmp_path,
        "20261227-100000-003.md",
        submitter="report-session",
        question_type="report",
        posts=(uwi_thread.Post(id="r3", author="agent", kind="report", at="2026-12-27T10:00:00+09:00", body="返信なし報告"),),
    )

    reply_events = candidates_wi._wi_candidate_events(  # noqa: SLF001
        candidates_wi._processed_wi_filenames(_bash_record("atk wi reply 20261227-100000-001.md --body-file reply.md")),  # noqa: SLF001
        "reply-only-session",
    )
    assert [e["wi_file"] for e in reply_events] == ["20261227-100000-001.md"]
    assert reply_events[0]["kind"] == "wi-user-response"
    assert "案Aにしますか？" in reply_events[0]["text"]
    assert "条件を変えて進めて" in reply_events[0]["text"]
    assert "条件を変更します" in reply_events[0]["text"]

    report_events = candidates_wi._wi_candidate_events(set(), "report-session")  # noqa: SLF001
    assert [e["wi_file"] for e in report_events] == ["20261227-100000-002.md"]
    assert report_events[0]["kind"] == "wi-user-response"
    assert "作業報告本文" in report_events[0]["text"]
    assert "ここも直してほしい" in report_events[0]["text"]
