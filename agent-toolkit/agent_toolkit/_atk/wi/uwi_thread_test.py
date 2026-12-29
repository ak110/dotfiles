import dataclasses
import datetime
import json
import pathlib
from typing import Any

import pytest

from agent_toolkit._atk.wi import entries, frontmatter, uwi_answers, uwi_reply, uwi_scan, uwi_thread
from agent_toolkit._atk.wi import uwi as uwi_module
from agent_toolkit._atk.wi.mutations import transitions
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import operation_approvals
from agent_toolkit._testing.wi_bodies import question_json
from agent_toolkit._testing.wi_entry_files import entry_path as _fixed_path
from agent_toolkit._testing.wi_mutations_support import _disable_transition_git
from agent_toolkit._testing.wi_sync_stub import disable_git_sync
from agent_toolkit.atk_test import _setup_notes

_REQUEST = {
    "request_id": "r1",
    "tool_name": "Bash",
    "tool_input": {"command": "echo ok"},
    "cwd": "/repo",
    "target_repo": "github.com/example/foo",
    "scope": "once",
    "allow_choice": "許可する",
}


def _question(
    question: str = "どちらにしますか？", choices: tuple[str, ...] = ("A", "B"), body: str = ""
) -> uwi_thread.QuestionInput:
    parsed, _extra, _type = uwi_thread.question_input_from_json(question_json(question, choices, body=body))
    return parsed


def _write_thread(notes: pathlib.Path, name: str, thread: uwi_thread.Thread, **metadata: object) -> pathlib.Path:
    path = _fixed_path(notes, name)
    data = {"state": "inbox", "type": "uwi", "target_repo": "github.com/example/foo", "question_type": "choice", **metadata}
    path.write_text(frontmatter.serialize_frontmatter(data, thread.render()), encoding="utf-8")
    return path


def _thread(path: pathlib.Path) -> uwi_thread.Thread:
    return uwi_thread.parse(uwi_thread.body_of(path.read_text(encoding="utf-8")))


def _last_id(path: pathlib.Path) -> str | None:
    post = uwi_thread.last_user_post(path.read_text(encoding="utf-8"))
    return None if post is None else post.id


def _reply(notes: pathlib.Path, path: pathlib.Path, body: str, question: uwi_thread.QuestionInput | None = None) -> None:
    uwi_reply.reply_uwi(notes, filename=path.name, body=body, question=question, read_post=_last_id(path))


@pytest.fixture
def notes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    root = _setup_notes(tmp_path)
    disable_git_sync(monkeypatch)
    _disable_transition_git(monkeypatch)
    return root


def test_render_and_parse_keep_headings_and_rules_inside_posts() -> None:
    thread = uwi_thread.new_question_thread(_question(body="背景\n\n## 見出し\n\n---\n本文"))
    thread = thread.with_posts([*thread.posts, uwi_thread.user_post("# 回答の見出し\n\n---\n日付順")])
    parsed = uwi_thread.parse(thread.render())
    assert parsed == thread
    assert parsed.posts[1].body == "# 回答の見出し\n\n---\n日付順"


def test_user_post_rejects_markers() -> None:
    with pytest.raises(WebInputError):
        uwi_thread.user_post(f"回答\n{uwi_thread.THREAD_END_MARKER}")


def test_question_validation_requires_choices_only() -> None:
    for choices in ((), ("A",)):
        with pytest.raises(WebInputError, match="選択肢が2つ以上"):
            uwi_thread.validate_question(_question(choices=choices))
    question = uwi_thread.QuestionInput("折り返した\n問い？", _question().choices)
    assert uwi_thread.validate_question(question).question == "折り返した 問い？"


_SAVED_GROUNDS_MARKER = (
    '<!-- atk-uwi-post {"id":"q1","author":"agent","kind":"question","at":"2026-12-14T00:00:00+09:00",'
    '"question":"実行してよいですか？","choices":[{"label":"許可する","description":"実行する"},'
    '{"label":"許可しない","description":""}],"reason":"承認を代行できない","verification":"不要（認可）"} -->'
)


def test_saved_question_with_grounds_keeps_its_marker_and_approval(notes: pathlib.Path) -> None:
    display = operation_approvals.request_display(_REQUEST)
    body = f"```json\n{display}\n```"
    text = f"\n# 実行の承認\n\n{_SAVED_GROUNDS_MARKER}\n\n{body}\n\n{uwi_thread.THREAD_END_MARKER}\n"
    thread = uwi_thread.parse(text)
    assert thread.render() == text
    approved = (
        "実行してよいですか？\n- 許可する: 実行する\n- 許可しない: \n"
        f"尋ねる理由: 承認を代行できない\n確かめ方: 不要（認可）\n\n{body}"
    )
    assert thread.posts[0].approval_text() == approved
    metadata: dict[str, object] = {"permission_request": _REQUEST}
    operation_approvals.bind_answer(metadata, approved, "許可する", choices=["許可する", "許可しない"])
    answered = thread.with_posts([*thread.posts, uwi_thread.user_post("許可する")])
    path = _write_thread(notes, "20261214-000000-019.md", answered, **metadata)
    assert _approval_matches(path)
    _reply(notes, path, body="実行します。")
    assert _SAVED_GROUNDS_MARKER in path.read_text(encoding="utf-8")
    assert _consume(path)


@pytest.mark.parametrize("key", ["reason", "verification"])
@pytest.mark.parametrize("kind", ["question", "report"])
def test_new_entry_refuses_a_marker_with_retired_fields(key: str, kind: str) -> None:
    from agent_toolkit._atk.wi import add_validation

    thread = (
        uwi_thread.new_question_thread(_question())
        if kind == "question"
        else uwi_thread.new_report_thread("# 報告: 通知\n\n本文")
    )
    fields: dict[str, Any] = {key: "書いた値"}
    body = thread.with_posts([dataclasses.replace(thread.posts[0], **fields)]).render()
    with pytest.raises(WebInputError, match="廃止した欄") as refused:
        add_validation.thread_body(
            body, {}, question_type="choice" if kind == "question" else "report", choices=None, source="agent"
        )
    assert "body" in refused.value.next_action


def test_awaiting_and_pending_follow_posts(notes: pathlib.Path) -> None:
    path = _write_thread(notes, "20261214-000000-001.md", uwi_thread.new_question_thread(_question()))
    text = path.read_text(encoding="utf-8")
    assert not uwi_scan.is_uwi_answered(text)
    assert not uwi_scan.has_pending_user_post(text)
    _reply(notes, path, body="確認中です。")
    text = path.read_text(encoding="utf-8")
    assert not uwi_scan.is_uwi_answered(text), "回答前の経過の返事は回答待ちを保つ"
    assert uwi_module.answer_uwi(notes, filename=path.name, answer="A")
    text = path.read_text(encoding="utf-8")
    assert uwi_scan.is_uwi_answered(text)
    assert uwi_scan.has_pending_user_post(text)
    _reply(notes, path, body="Aで進めます。")
    text = path.read_text(encoding="utf-8")
    assert uwi_scan.is_uwi_answered(text), "回答後の返事は回答待ちに戻さない"
    assert not uwi_scan.has_pending_user_post(text), "どの種類のエージェントの投稿でも未処理の投稿は解消する"
    _reply(notes, path, body="", question=_question("どの順にしますか？", ("新しい順", "古い順")))
    text = path.read_text(encoding="utf-8")
    assert not uwi_scan.is_uwi_answered(text), "聞き直しで回答待ちに戻る"
    assert uwi_scan.answer_label(text) == "unanswered"


def test_question_answer_reply_from_user_without_answer(notes: pathlib.Path) -> None:
    path = _write_thread(notes, "20261214-000000-002.md", uwi_thread.new_question_thread(_question()))
    assert uwi_module.answer_uwi(notes, filename=path.name, answer="Bを選ぶと何が起きますか？")
    _reply(notes, path, body="Bでは名前順になります。")
    text = path.read_text(encoding="utf-8")
    assert uwi_scan.is_uwi_answered(text)
    assert not uwi_scan.has_pending_user_post(text)


def test_user_can_edit_or_cancel_only_until_next_agent_post(notes: pathlib.Path) -> None:
    path = _write_thread(notes, "20261214-000000-003.md", uwi_thread.new_question_thread(_question()))
    assert uwi_module.answer_uwi(notes, filename=path.name, answer="A", edit_latest=True, allow_clear=True)
    assert uwi_module.answer_uwi(notes, filename=path.name, answer="B", edit_latest=True, allow_clear=True)
    assert [post.body for post in _thread(path).posts if post.is_user] == ["B"]
    assert uwi_module.answer_uwi(notes, filename=path.name, answer="", edit_latest=True, allow_clear=True)
    assert not uwi_scan.is_uwi_answered(path.read_text(encoding="utf-8"))
    assert uwi_module.answer_uwi(notes, filename=path.name, answer="A", edit_latest=True, allow_clear=True)
    _reply(notes, path, body="了解しました。")
    with pytest.raises(WebInputError, match="取り消せる回答"):
        uwi_module.answer_uwi(notes, filename=path.name, answer="", edit_latest=True, allow_clear=True)
    assert uwi_module.answer_uwi(notes, filename=path.name, answer="やはりB", edit_latest=True, allow_clear=True)
    assert [post.body for post in _thread(path).posts if post.is_user] == ["A", "やはりB"]


def _approval_matches(path: pathlib.Path) -> bool:
    metadata, body = frontmatter.parse_frontmatter(path.read_text(encoding="utf-8")) or ({}, "")
    from agent_toolkit._atk.wi import uwi_body

    parts = uwi_body.approval_parts(body)
    return parts is not None and operation_approvals.matches(
        metadata, parts.question, parts.answer, _REQUEST, choices=parts.choices
    )


def _consume(path: pathlib.Path) -> bool:
    parsed = frontmatter.parse_frontmatter(path.read_text(encoding="utf-8"))
    assert parsed is not None
    metadata, body = parsed
    from agent_toolkit._atk.wi import uwi_body

    parts = uwi_body.approval_parts(body)
    assert parts is not None
    consumed = operation_approvals.consume(metadata, parts.question, parts.answer, _REQUEST, choices=parts.choices)
    path.write_text(frontmatter.serialize_frontmatter(metadata, body), encoding="utf-8")
    return consumed


def _permission_thread(notes: pathlib.Path, name: str) -> pathlib.Path:
    question = uwi_thread.QuestionInput(
        "実行してよいですか？",
        (uwi_thread.Choice("許可する"), uwi_thread.Choice("許可しない")),
        body="```json\n" + operation_approvals.request_display(_REQUEST) + "\n```",
    )
    return _write_thread(notes, name, uwi_thread.new_question_thread(question), permission_request=_REQUEST)


def test_approval_follows_latest_user_post_after_latest_question(notes: pathlib.Path) -> None:
    path = _permission_thread(notes, "20261214-000000-004.md")
    assert not _approval_matches(path), "エージェントだけが投稿した間は承認にならない"
    uwi_module.answer_uwi(notes, filename=path.name, answer="許可する")
    assert _approval_matches(path), "問いの直後の許可"
    _reply(notes, path, body="実行します。")
    assert _approval_matches(path), "許可の後の返事は承認を保つ"
    uwi_module.answer_uwi(notes, filename=path.name, answer="やはり止めてください")
    assert not _approval_matches(path), "許可の後の別の投稿で最新が有効になる"
    uwi_module.answer_uwi(notes, filename=path.name, answer=" \t許可する\t ")
    assert _approval_matches(path), "別の投稿の後の許可は最新の投稿として承認になる"
    assert _consume(path), "最後の許可で1回消費できる"
    assert not _approval_matches(path), "消費済みの承認は残らない"


def test_reask_invalidates_previous_permission(notes: pathlib.Path) -> None:
    path = _permission_thread(notes, "20261214-000000-005.md")
    uwi_module.answer_uwi(notes, filename=path.name, answer="許可する")
    assert _approval_matches(path)
    reask = uwi_thread.QuestionInput(
        "条件を変えて実行してよいですか？",
        (uwi_thread.Choice("許可する"), uwi_thread.Choice("許可しない")),
        body="```json\n" + operation_approvals.request_display(_REQUEST) + "\n```",
    )
    _reply(notes, path, body="", question=reask)
    assert not _approval_matches(path), "聞き直しより前の許可は新しい問いの承認に使わない"
    uwi_module.answer_uwi(notes, filename=path.name, answer="許可しない")
    assert not _approval_matches(path), "新しい問いへ許可しなければ承認にならない"
    uwi_module.answer_uwi(notes, filename=path.name, answer="許可する")
    assert _approval_matches(path), "新しい問いへの許可は承認になる"
    assert _consume(path)


def test_explicit_revocation_is_not_revived_by_later_post(notes: pathlib.Path) -> None:
    path = _permission_thread(notes, "20261214-000000-007.md")
    uwi_module.answer_uwi(notes, filename=path.name, answer="許可する")
    parsed = frontmatter.parse_frontmatter(path.read_text(encoding="utf-8"))
    assert parsed is not None
    metadata, body = parsed
    metadata["operation_approval"] = {**metadata["operation_approval"], "state": "revoked"}
    path.write_text(frontmatter.serialize_frontmatter(metadata, body), encoding="utf-8")
    uwi_module.answer_uwi(notes, filename=path.name, answer="止めてください")
    uwi_module.answer_uwi(notes, filename=path.name, answer="許可する")
    assert not _approval_matches(path), "取消済みの承認は後の投稿で復活しない"


def test_consumed_approval_is_not_revived(notes: pathlib.Path) -> None:
    path = _permission_thread(notes, "20261214-000000-006.md")
    uwi_module.answer_uwi(notes, filename=path.name, answer="許可する")
    parsed = frontmatter.parse_frontmatter(path.read_text(encoding="utf-8"))
    assert parsed is not None
    metadata, body = parsed
    from agent_toolkit._atk.wi import uwi_body

    parts = uwi_body.approval_parts(body)
    assert parts is not None
    assert operation_approvals.consume(metadata, parts.question, parts.answer, _REQUEST, choices=parts.choices)
    path.write_text(frontmatter.serialize_frontmatter(metadata, body), encoding="utf-8")
    uwi_module.answer_uwi(notes, filename=path.name, answer="もう一度許可する")
    uwi_module.answer_uwi(notes, filename=path.name, answer="許可する")
    assert not _approval_matches(path)


def test_post_approval_affirmative_adopts_and_problem_continues(notes: pathlib.Path) -> None:
    fixed = uwi_thread.QuestionInput(
        uwi_thread.POST_APPROVAL_QUESTION,
        (uwi_thread.Choice("その対応で問題無い"), uwi_thread.Choice("問題がある")),
    )
    adopted = _write_thread(
        notes,
        "20261214-000000-007.md",
        uwi_thread.new_report_thread("# 報告: 作業\n\n結果", question=fixed),
        question_type="post-approval",
    )
    uwi_module.answer_uwi(notes, filename=adopted.name, answer="その対応で問題無い")
    assert entries.entry_state_of(adopted) == "adopted"
    other = _write_thread(
        notes,
        "20261214-000000-008.md",
        uwi_thread.new_report_thread("# 報告: 作業\n\n結果", question=fixed),
        question_type="post-approval",
    )
    uwi_module.answer_uwi(notes, filename=other.name, answer="問題がある")
    text = other.read_text(encoding="utf-8")
    assert entries.entry_state_of(other) == "inbox"
    assert uwi_scan.has_pending_user_post(text)


def test_report_reply_becomes_pending_and_not_awaiting(notes: pathlib.Path) -> None:
    path = _write_thread(
        notes, "20261214-000000-009.md", uwi_thread.new_report_thread("# 報告: 通知\n\n本文"), question_type="report"
    )
    text = path.read_text(encoding="utf-8")
    assert uwi_scan.answer_label(text) == "report"
    assert not uwi_scan.has_pending_user_post(text)
    uwi_module.answer_uwi(notes, filename=path.name, answer="この件を詳しく教えてください")
    assert uwi_scan.has_pending_user_post(path.read_text(encoding="utf-8"))
    _reply(notes, path, body="詳しくは次のとおりです。")
    assert not uwi_scan.has_pending_user_post(path.read_text(encoding="utf-8"))


def test_reask_after_report_reply_counts_as_awaiting(notes: pathlib.Path) -> None:
    path = _write_thread(
        notes, "20261214-000000-016.md", uwi_thread.new_report_thread("# 報告: 通知\n\n本文"), question_type="report"
    )
    uwi_module.answer_uwi(notes, filename=path.name, answer="これはどちらで直しますか")
    assert uwi_scan.answer_label(path.read_text(encoding="utf-8")) == "report", "返信の後もエージェントの問いが無い間は報告"
    _reply(notes, path, body="", question=_question("AとBのどちらで直しますか？"))
    text = path.read_text(encoding="utf-8")
    assert not uwi_scan.is_report(text)
    assert uwi_scan.answer_label(text) == "unanswered"
    assert not uwi_scan.is_uwi_answered(text)
    uwi_module.answer_uwi(notes, filename=path.name, answer="A")
    assert uwi_scan.answer_label(path.read_text(encoding="utf-8")) == "answered"


def test_closed_thread_reply_from_screen_appends_and_reopens(notes: pathlib.Path) -> None:
    for name, state in (("20261214-000000-017.md", "adopted"), ("20261214-000000-018.md", "rejected")):
        thread = uwi_thread.new_question_thread(_question())
        thread = thread.with_posts([*thread.posts, uwi_thread.user_post("A")])
        path = _write_thread(notes, name, thread, state=state)
        with pytest.raises(WebInputError, match="取り消せる回答がありません"):
            uwi_module.answer_uwi(notes, filename=name, answer="", allow_clear=True, edit_latest=True)
        assert uwi_module.answer_uwi(notes, filename=name, answer="やはりBも見てください", allow_clear=True, edit_latest=True)
        posts = _thread(path).posts
        assert [post.body for post in posts if post.is_user] == ["A", "やはりBも見てください"]
        assert entries.entry_state_of(path) == "inbox"


def test_user_own_question_is_authored_by_user_and_awaits_answer(
    notes: pathlib.Path, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from agent_toolkit import atk
    from agent_toolkit._atk.wi import add_validation

    body = add_validation.thread_body("今週の予定を決めますか？\n\n背景", {}, question_type="yes-no", choices=None, source=None)
    thread = uwi_thread.parse(body)
    assert thread.posts[0].author == uwi_thread.AUTHOR_USER
    assert thread.posts[0].kind == uwi_thread.KIND_QUESTION
    assert thread.awaiting_answer()
    assert not thread.pending_user_posts()
    assert not thread.notifiable_agent_posts()
    answered = thread.with_posts([*thread.posts, uwi_thread.user_post("はい")])
    assert answered.answered() and answered.pending_user_posts()
    name = "20260101-000000-011.md"
    latest = answered.with_posts([*answered.posts, uwi_thread.question_post(_question())])
    _write_thread(notes, name, latest)
    with pytest.raises(SystemExit) as exited:
        atk.main(["wi", "show", "--skip-pull", "--thread", name], home=tmp_path)
    assert exited.value.code == 0
    shown = capsys.readouterr().out
    assert [line.split(" · ")[0] for line in shown.splitlines() if " · " in line and not line.startswith("#")] == [
        "ユーザー",
        "ユーザー",
        "エージェント",
    ]


def test_long_first_line_of_user_question_is_kept() -> None:
    from agent_toolkit._atk.wi import add_validation

    line = "あ" * 230 + "末尾の語"
    thread = uwi_thread.parse(
        add_validation.thread_body(line + "\n2行目", {}, question_type="yes-no", choices=None, source=None)
    )
    assert len(thread.title) <= 200
    assert line in thread.posts[0].body and "2行目" in thread.posts[0].body


def test_show_answer_section_lists_user_posts(notes: pathlib.Path) -> None:
    import argparse

    from agent_toolkit._atk.wi import show

    thread = uwi_thread.new_question_thread(_question())
    thread = thread.with_posts([*thread.posts, uwi_thread.user_post("## 見出し付きの回答\n\nA")])
    text = "---\ntype: uwi\n---\n" + thread.render()
    shown = show._display_body(text, "uwi", argparse.Namespace(section=["回答"]))  # pylint: disable=protected-access
    assert shown.startswith("#### 回答\n") and "見出し付きの回答" in shown and "A" in shown
    empty = show._display_body(  # pylint: disable=protected-access
        "---\ntype: uwi\n---\n" + uwi_thread.new_question_thread(_question()).render(),
        "uwi",
        argparse.Namespace(section=["回答"]),
    )
    assert "ユーザーの投稿はまだない" in empty


def _close(notes: pathlib.Path, name: str, action: str, reply: str, dispositions: str | None = None) -> None:
    transitions.transition_entries(
        notes,
        action=action,
        filenames=[name],
        now=datetime.datetime(2026, 12, 14, tzinfo=datetime.UTC),
        closing_reply=reply,
        actor_is_agent=True,
        answer_dispositions=dispositions,
    )


def test_closing_reply_is_a_post_and_dispositions_stay_required(notes: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agent_toolkit._atk.wi.lease.guard", lambda *_args, **_kwargs: None)
    path = _write_thread(notes, "20261214-000000-010.md", uwi_thread.new_question_thread(_question()))
    uwi_module.answer_uwi(notes, filename=path.name, answer="A")
    with pytest.raises(WebInputError):
        _close(notes, path.name, "adopt", "Aで反映しました。")
    _close(
        notes,
        path.name,
        "adopt",
        "Aで反映しました。",
        json.dumps({path.name: {"reason": "選好の回答で保存対象外", "post": _last_id(path)}}),
    )
    thread = _thread(path)
    assert thread.posts[-1].kind == uwi_thread.KIND_CLOSING
    assert thread.posts[-1].body == "Aで反映しました。"
    assert "## 処理結果" in thread.tail
    assert entries.entry_state_of(path) == "adopted"


def test_reply_after_close_reopens_to_inbox(notes: pathlib.Path) -> None:
    path = _write_thread(notes, "20261214-000000-011.md", uwi_thread.new_question_thread(_question()))
    uwi_module.answer_uwi(notes, filename=path.name, answer="A")
    _close(
        notes, path.name, "reject", "今回は見送ります。", json.dumps({path.name: {"reason": "見送り", "post": _last_id(path)}})
    )
    assert entries.entry_state_of(path) == "rejected"
    assert uwi_module.answer_uwi(notes, filename=path.name, answer="なぜ見送るのですか？")
    text = path.read_text(encoding="utf-8")
    assert entries.entry_state_of(path) == "inbox"
    assert uwi_scan.has_pending_user_post(text)
    assert "## 処理結果" in _thread(path).tail


def test_conversation_delivery_once_per_user_post(notes: pathlib.Path) -> None:
    path = _write_thread(notes, "20261214-000000-012.md", uwi_thread.new_question_thread(_question()))
    state: dict = {"uwi_awaiting_answer": [path.name]}

    def deliver() -> dict[str, list[str]]:
        finished, answered, keys = uwi_answers.find_settled(notes, [path.name], state)
        uwi_answers.record_settled(state, finished, answered, keys)
        return answered

    assert deliver() == {}
    uwi_module.answer_uwi(notes, filename=path.name, answer="A")
    assert deliver() == {"github.com/example/foo": [path.name]}
    assert deliver() == {}, "同じ投稿は二度届けない"
    _reply(notes, path, body="", question=_question("本当に？", ("はい", "いいえ")))
    uwi_module.answer_uwi(notes, filename=path.name, answer="はい")
    assert deliver() == {"github.com/example/foo": [path.name]}, "聞き直し後の回答も届く"
    assert path.name in state["uwi_awaiting_answer"]


def test_notifiable_agent_posts() -> None:
    thread = uwi_thread.new_question_thread(_question())
    assert thread.notifiable_agent_posts() == thread.posts
    progress = uwi_thread.agent_post("経過", kind=uwi_thread.KIND_REPLY)
    assert thread.with_posts([*thread.posts, progress]).notifiable_agent_posts() == thread.posts
    answered = thread.with_posts([*thread.posts, uwi_thread.user_post("A"), progress])
    assert answered.notifiable_agent_posts() == ()
    next_question = uwi_thread.question_post(_question("再確認しますか？"))
    assert answered.with_posts([*answered.posts, next_question]).notifiable_agent_posts() == (next_question,)
    own = uwi_thread.new_question_thread(_question(), author=uwi_thread.AUTHOR_USER)
    assert own.notifiable_agent_posts() == ()
    report = uwi_thread.new_report_thread("# 報告: 完了")
    assert report.notifiable_agent_posts() == ()
    approval = uwi_thread.new_report_thread("# 報告: 完了", question=_question())
    assert approval.notifiable_agent_posts() == approval.posts


def test_legacy_format_unchanged(notes: pathlib.Path) -> None:
    path = _fixed_path(notes, "20261214-000000-013.md")
    path.write_text(
        "---\nstate: inbox\ntype: uwi\ntarget_repo: github.com/example/foo\nquestion_type: yes-no\n---\n\n"
        f"## 質問\n\n問い？\n\n## 回答\n\n{uwi_module.ANSWER_MARKER}\n",
        encoding="utf-8",
    )
    assert not uwi_scan.is_uwi_answered(path.read_text(encoding="utf-8"))
    uwi_module.answer_uwi(notes, filename=path.name, answer="はい")
    text = path.read_text(encoding="utf-8")
    assert text.endswith(f"{uwi_module.ANSWER_MARKER}\nはい\n")
    assert uwi_scan.is_uwi_answered(text) and uwi_scan.has_pending_user_post(text)
    assert uwi_scan.pending_delivery_key(path.name, text) == path.name
    uwi_module.answer_uwi(notes, filename=path.name, answer="", allow_clear=True)
    assert not uwi_scan.is_uwi_answered(path.read_text(encoding="utf-8"))
    with pytest.raises(WebInputError, match="旧形式"):
        _reply(notes, path, body="", question=_question())


def test_user_own_question_can_be_edited_until_agent_posts() -> None:
    from agent_toolkit._atk.wi import add_validation
    from agent_toolkit._atk.wi.mutations import entry_edit

    data: dict[str, object] = {"type": "uwi", "state": "inbox", "question_type": "yes-no"}
    stored = add_validation.thread_body(
        "今週の予定をきめますか？\n\n背景", {}, question_type="yes-no", choices=None, source=None
    )
    edited = stored.replace("今週の予定をきめますか？", "今週の予定を決めますか？").replace("\n背景\n", "\n背景を直した\n")
    result = uwi_thread.parse(entry_edit.normalize_thread_edit(data, dict(data), stored, edited))
    assert result.title == "今週の予定を決めますか？"
    assert result.posts[0].question == "今週の予定を決めますか？"
    assert result.posts[0].body == "背景を直した"
    assert result.posts[0].id == uwi_thread.parse(stored).posts[0].id

    stored_thread = uwi_thread.parse(stored)
    answered = stored_thread.with_posts([*stored_thread.posts, uwi_thread.user_post("はい")]).render()
    edited_answered = answered.replace("今週の予定をきめますか？", "今週の予定を決めますか？")
    assert (
        uwi_thread.parse(entry_edit.normalize_thread_edit(data, dict(data), answered, edited_answered)).title
        == "今週の予定を決めますか？"
    ), "エージェントの投稿の前は自分の回答の後も直せる"
    broken = answered.replace("\nはい\n", "\nいいえ\n")
    with pytest.raises(WebInputError, match="表題と1件目の本文だけ"):
        entry_edit.normalize_thread_edit(data, dict(data), answered, broken)

    after_agent = uwi_thread.parse(answered)
    after_agent = after_agent.with_posts(
        [*after_agent.posts, uwi_thread.agent_post("決めます。", kind=uwi_thread.KIND_REPLY)]
    ).render()
    with pytest.raises(WebInputError, match="エージェントの投稿の後は書き換えられない") as error:
        entry_edit.normalize_thread_edit(
            data, dict(data), after_agent, after_agent.replace("今週の予定をきめますか？", "別の問い")
        )
    assert "回答欄" in str(error.value.next_action)


def test_user_cannot_confirm_report_with_pending_reply(notes: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agent_toolkit._atk.wi.lease.guard", lambda *_args, **_kwargs: None)
    path = _write_thread(
        notes, "20261214-000000-030.md", uwi_thread.new_report_thread("# 報告: 通知\n\n本文"), question_type="report"
    )
    now = datetime.datetime(2026, 12, 14, tzinfo=datetime.UTC)
    uwi_module.answer_uwi(notes, filename=path.name, answer="名前順にもできますか？")
    with pytest.raises(WebInputError, match="返信への返事を待っている報告は確認できない") as error:
        transitions.transition_entries(notes, action="adopt", filenames=[path.name], now=now)
    assert "エージェントの返事を待って" in str(error.value.next_action)
    assert entries.entry_state_of(path) == "inbox"

    _close(
        notes,
        path.name,
        "adopt",
        "名前順にもできます。",
        json.dumps({path.name: {"reason": "質問への回答で保存対象外", "post": _last_id(path)}}),
    )
    assert entries.entry_state_of(path) == "adopted"

    other = _write_thread(
        notes, "20261214-000000-031.md", uwi_thread.new_report_thread("# 報告: 通知\n\n本文"), question_type="report"
    )
    uwi_module.answer_uwi(notes, filename=other.name, answer="名前順にもできますか？")
    _reply(notes, other, body="できます。")
    assert transitions.transition_entries(notes, action="adopt", filenames=[other.name], now=now)
    assert entries.entry_state_of(other) == "adopted"


def test_request_history_tracks_each_turn_without_using_dependencies(notes: pathlib.Path) -> None:
    from agent_toolkit._atk.wi import request_thread

    name = "20260101-000000-001.md"
    root = _fixed_path(notes, name)
    root.write_text(
        "---\ntype: awi\nstate: inbox\ntarget_repo: github.com/example/foo\n---\n# 写真を整理する\n", encoding="utf-8"
    )
    question = uwi_thread.new_question_thread(_question())
    child = "20260101-000000-002.md"
    _write_thread(notes, "20260101-000000-003.md", question)
    answer = uwi_thread.user_post("A")
    for thread, turn in (
        (question, "ユーザーの番"),
        (question.with_posts([*question.posts, answer]), "エージェントの番"),
        (question.with_posts([*question.posts, answer, uwi_thread.question_post(_question("どの形式？"))]), "ユーザーの番"),
    ):
        _write_thread(notes, child, thread, origin_awi=[name])
        sections = request_thread.read(notes, child)
        assert any("写真を整理する" in body for _, body in sections)
        assert turn in sections[-1][0]
        assert not any("000000-003.md" in title for title, _ in sections)
