import json
import pathlib
import re
import shlex
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.loop import failure_questions
from agent_toolkit._atk.serve import uwi_thread_view
from agent_toolkit._atk.wi import entries, partial_record, sync, uwi_reply, uwi_scan, uwi_thread
from agent_toolkit._atk.wi import frontmatter as wi_frontmatter
from agent_toolkit._atk.wi import uwi as uwi_module
from agent_toolkit._atk.wi.batch import parse_show_batch
from agent_toolkit._atk.wi.mutations import transitions
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import plugin_manifest
from agent_toolkit._testing.wi_bodies import question_json
from agent_toolkit._testing.wi_entry_files import entry_path
from agent_toolkit._testing.wi_mutations_transitions_support import _patch_bulk_git
from agent_toolkit.atk_test import _setup_notes

_UWI = "20261125-101303-001.md"
_REVIEW_REASON = "テストのため送信前レビューを省略"


@pytest.fixture(name="notes")
def _notes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    _patch_bulk_git(monkeypatch, [])
    monkeypatch.setattr(uwi_module._wi_sync, "commit_guarded", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("agent_toolkit._atk.wi.lease.guard", lambda *_args, **_kwargs: None)
    notes = _setup_notes(tmp_path)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv("AI_AGENT", "1")
    (tmp_path / "reply.md").write_text("その形で進めます。", encoding="utf-8")
    return notes


def _question(notes: pathlib.Path, repo: str = "github.com/example/foo", **metadata: Any) -> pathlib.Path:
    question, _extra, _type = uwi_thread.question_input_from_json(question_json("どちらにしますか？", ("A", "B")))
    path = entry_path(notes, _UWI)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"state": "inbox", "type": "uwi", "target_repo": repo, "question_type": "choice", **metadata}
    path.write_text(
        wi_frontmatter.serialize_frontmatter(data, uwi_thread.new_question_thread(question).render()), encoding="utf-8"
    )
    return path


def _answer(notes: pathlib.Path, answer: str) -> None:
    assert uwi_module.answer_uwi(notes, filename=_UWI, answer=answer, edit_latest=True, allow_clear=True)


def _atk(notes: pathlib.Path, *args: str) -> object:
    with pytest.raises(SystemExit) as exited:
        atk.main(["wi", *args], home=notes.parent)
    return exited.value.code


def _shown_id(notes: pathlib.Path, capsys: pytest.CaptureFixture[str], *args: str) -> str:
    capsys.readouterr()
    assert _atk(notes, "show", _UWI, *args) == 0
    found = re.search(r"^最後のユーザーの投稿のID: (\w+)", capsys.readouterr().out, re.MULTILINE)
    assert found is not None
    return found[1]


def _operate(notes: pathlib.Path, operation: str, read_id: str | None) -> object:
    if operation == "reply":
        post = () if read_id is None else (f"--post={read_id}",)
        return _atk(
            notes,
            "reply",
            _UWI,
            *post,
            f"--body-file={notes.parent / 'reply.md'}",
            f"--review-unavailable-reason={_REVIEW_REASON}",
        )
    value = {"artifact": "AWIの完成条件へAを明記"} | ({} if read_id is None else {"post": read_id})
    selected = ("--all", "--yes", "--target-repo=github.com/example/foo") if operation == "all" else (_UWI,)
    action = "adopt" if operation == "all" else operation
    return _atk(notes, action, *selected, f"--answer-dispositions={json.dumps({_UWI: value})}")


@pytest.mark.parametrize("operation", ["adopt", "reject", "all", "reply"])
@pytest.mark.parametrize("change", ["rewritten", "added", "rewritten-and-added", "unspecified"])
def test_answer_changed_after_reading_is_shown_and_the_suggested_command_succeeds(
    notes: pathlib.Path, capsys: pytest.CaptureFixture[str], operation: str, change: str
) -> None:
    path = _question(notes)
    _answer(notes, "A")
    read_id: str | None = _shown_id(notes, capsys)
    if change == "rewritten":
        _answer(notes, "やはりBで、名前順にしてください")
    elif change == "rewritten-and-added":
        _answer(notes, "やはりBで、名前順にしてください")
        uwi_module.answer_uwi(notes, filename=_UWI, answer="急ぎません")
    elif change == "added":
        uwi_module.answer_uwi(notes, filename=_UWI, answer="やはりBで、名前順にしてください")
    else:
        read_id = None
    before = path.read_bytes()
    assert _operate(notes, operation, read_id)
    refused = capsys.readouterr().err
    assert path.read_bytes() == before
    assert ("名前順にしてください" if change != "unspecified" else "\n\nA\n") in refused

    suggested = next(
        shlex.split(line[line.index("atk wi ") :]) for line in refused.splitlines() if "再実行する: atk wi " in line
    )
    if operation == "reply":
        suggested.extend((f"--body-file={notes.parent / 'reply.md'}", f"--review-unavailable-reason={_REVIEW_REASON}"))
    assert _atk(notes, *suggested[2:]) == 0
    state = {"adopt": "adopted", "all": "adopted", "reject": "rejected", "reply": "inbox"}[operation]
    assert entries.entry_state_of(path) == state


@pytest.mark.parametrize("extra", [(), ("--dry-run",)], ids=["save", "dry-run"])
def test_append_to_a_thread_is_refused_and_leads_to_the_reply(
    notes: pathlib.Path, capsys: pytest.CaptureFixture[str], extra: tuple[str, ...]
) -> None:
    path = _question(notes)
    _answer(notes, "A")
    _shown_id(notes, capsys)
    _answer(notes, "やはりBで、名前順にしてください")
    before = path.read_bytes()
    assert _atk(notes, "edit", _UWI, "--append", f"--body-file={notes.parent / 'reply.md'}", *extra) == 1
    assert f"atk wi reply {_UWI}" in capsys.readouterr().err
    assert path.read_bytes() == before


def test_agent_post_cannot_be_added_without_reading_the_answer(notes: pathlib.Path) -> None:
    path = _question(notes)
    _answer(notes, "A")
    text = path.read_text(encoding="utf-8")
    post = uwi_thread.agent_post("その形で進めます。", kind=uwi_thread.KIND_REPLY)
    with pytest.raises(WebInputError, match="読んだと確かめられない"):
        uwi_thread.add_agent_post(text, post, read_post=None)
    last = uwi_thread.last_user_post(text)
    assert last is not None
    updated, _inserted = uwi_thread.add_agent_post(text, post, read_post=last.id)
    assert not uwi_scan.has_pending_user_post(updated)


def test_partial_record_stays_out_of_the_conversation(notes: pathlib.Path) -> None:
    path = _question(notes)
    _answer(notes, "A")
    record = notes.parent / "record.md"
    heads = ("a" * 40, "b" * 40)
    before = uwi_thread.parse(uwi_thread.body_of(path.read_text(encoding="utf-8"))).posts
    for head in heads:
        record.write_text(partial_record.body(head), encoding="utf-8")
        assert _atk(notes, "edit", _UWI, "--append", f"--body-file={record}") == 0
    text = path.read_text(encoding="utf-8")
    assert uwi_thread.parse(uwi_thread.body_of(text)).posts == before
    assert uwi_scan.has_pending_user_post(text)
    assert partial_record.heads(text) == set(heads)

    last = uwi_thread.last_user_post(text)
    assert last is not None
    assert _operate(notes, "adopt", last.id) == 0
    text = path.read_text(encoding="utf-8")
    assert partial_record.heads(text) == set(heads)
    shown = uwi_thread_view.detail_fields(uwi_thread.body_of(text), lambda markdown, _written: markdown, closed=True)
    assert "- 採否: adopted" in str(shown) and "a" * 40 not in str(shown) and "途中成果の統合記録" not in str(shown)


@pytest.mark.parametrize("operation", ["adopt", "reject", "reply"])
def test_read_answer_is_accepted_at_once(notes: pathlib.Path, capsys: pytest.CaptureFixture[str], operation: str) -> None:
    _question(notes)
    _answer(notes, "A")
    assert _operate(notes, operation, _shown_id(notes, capsys, "--section=回答")) == 0


@pytest.mark.parametrize("operation", ["adopt", "reply"])
def test_canceled_answer_is_not_treated_as_read(
    notes: pathlib.Path, capsys: pytest.CaptureFixture[str], operation: str
) -> None:
    path = _question(notes)
    _answer(notes, "A")
    read_id = _shown_id(notes, capsys)
    _answer(notes, "")
    before = path.read_bytes()
    assert _operate(notes, operation, read_id)
    assert path.read_bytes() == before


def test_question_without_user_post_needs_no_id(notes: pathlib.Path) -> None:
    path = _question(notes)
    assert _operate(notes, "reply", None) == 0
    assert _atk(notes, "adopt", _UWI, "--note=不要になった") == 0
    assert entries.entry_state_of(path) == "adopted"


def test_answer_during_recovery_keeps_the_failure_question(notes: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _question(
        notes, repo=plugin_manifest.required_text(failure_questions.children.PLUGIN_ROOT, "repository"), proposal_id="p"
    )
    transition = transitions.transition_entries

    def answer_first(*args: Any, **options: Any) -> list[str]:
        _answer(notes, "はい")
        return transition(*args, **options)

    with monkeypatch.context() as patch:
        patch.setattr(transitions, "transition_entries", answer_first)
        failure_questions.close_question(notes, "p", _UWI)
    assert entries.entry_state_of(path) == "inbox"


@pytest.mark.parametrize(
    ("state", "marks", "after"),
    [
        ("processing", {}, "processing"),
        ("inbox", {"next_step_missing": True}, "inbox"),
        ("inbox", {"next_step": "原因を確かめる"}, "inbox"),
        ("inbox", {}, "adopted"),
        ("hold", {}, "adopted"),
    ],
)
def test_confirming_an_acknowledgement_keeps_a_report_open_for_the_final_answer(
    notes: pathlib.Path, state: str, marks: dict[str, object], after: str
) -> None:
    path = _question(notes)
    data = {"state": state, "type": "uwi", "target_repo": "github.com/example/foo", "question_type": "report", **marks}
    report = uwi_thread.new_report_thread("止まっていた作業を再開した。")
    path.write_text(wi_frontmatter.serialize_frontmatter(data, report.render()), encoding="utf-8")
    _answer(notes, "なぜ？")
    post = uwi_thread.last_user_post(path.read_text(encoding="utf-8"))
    assert post is not None
    local = sync.Storage(local_only=True)
    uwi_reply.reply_uwi(
        notes,
        filename=_UWI,
        body="受け取りました。原因を調べます。",
        read_post=post.id,
        storage=local,
        question_review={"status": "unavailable", "reason": "試験の前提"},
    )
    current = path.read_text(encoding="utf-8")
    assert uwi_module.confirm_reply(notes, filename=_UWI, expected_content=current, storage=local)
    assert entries.entry_state_of(path) == after


def test_shown_example_closes_the_question_at_the_first_attempt(
    notes: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _question(notes)
    _answer(notes, "A")
    capsys.readouterr()
    assert _atk(notes, "show", _UWI, "--full") == 0
    assert parse_show_batch(capsys.readouterr().out)[0].raw_text == path.read_text(encoding="utf-8")
    assert _atk(notes, "show", _UWI) == 0
    shown = re.search(r"--answer-dispositions '(\{.*\})'", capsys.readouterr().out)
    assert shown is not None
    value = json.loads(shown[1])
    name_only = {_UWI: {**value[_UWI], "artifact": "20261126-101303-001.md"}}
    assert _atk(notes, "adopt", _UWI, f"--answer-dispositions={json.dumps(name_only)}") == 1
    assert path.is_file()
    assert _atk(notes, "adopt", _UWI, f"--answer-dispositions={shown[1]}") == 0
