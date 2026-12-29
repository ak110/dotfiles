import datetime
import json
import pathlib
from collections.abc import Callable
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import config_settings, git_sync, lane_integration_steps
from agent_toolkit._atk.wi import (
    background_sync,
    conflict_copy,
    frontmatter,
    mutations,
    sync,
    uwi,
    uwi_body,
    uwi_reply,
    uwi_thread,
)
from agent_toolkit._common import operation_approvals
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import git_repository as git
from agent_toolkit._testing.git_repository import leaf_git_commands as leaf_git_commands

pytestmark = pytest.mark.usefixtures("leaf_git_commands")
_NOW = datetime.datetime(2026, 12, 25, 9, tzinfo=datetime.UTC)
_LOCAL = sync.Storage(local_only=True)
_AWI, _OTHER, _UWI = (f"20261201-000000-00{number}.md" for number in (1, 2, 3))
_BODY = "# 題\n\n本文1\n\n" + "".join(f"行{number}\n" for number in range(12))

type _Clones = tuple[pathlib.Path, pathlib.Path]


def _path(notes: pathlib.Path, name: str) -> pathlib.Path:
    return notes / "2026/12" / name


def _entry(body: str, **metadata: Any) -> str:
    return frontmatter.serialize_frontmatter(
        {"target_repo": "github.com/x/y", "type": "awi", "state": "processing", "source": "agent", **metadata}, body
    )


def _attachment(notes: pathlib.Path, wi: str, name: str) -> pathlib.Path:
    path = notes / "attachments" / wi.removesuffix(".md") / name
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


@pytest.fixture(name="clones")
def _clones(tmp_path: pathlib.Path) -> _Clones:
    origin = git.init_bare_repository(tmp_path / "remote")
    report = uwi_thread.new_report_thread("# 報告\n\n結果", now=_NOW).render()
    first = git.init_repository(
        tmp_path / "first",
        initial_branch="main",
        origin=str(origin),
        files={
            f"2026/12/{_AWI}": _entry(_BODY),
            f"2026/12/{_OTHER}": _entry(_BODY),
            f"2026/12/{_UWI}": _entry(report, type="uwi", state="inbox", question_type="report"),
        },
        commit_message="初期",
    )
    git.run_git(first, "push", "-u", "origin", "main")
    second = tmp_path / "second"
    git.run_git(tmp_path, "clone", str(origin), str(second))
    return first, second


def _edit(notes: pathlib.Path, change: Callable[[str], str], name: str = _AWI) -> None:
    path = _path(notes, name)
    path.write_text(change(path.read_text(encoding="utf-8")), encoding="utf-8")
    git.commit_all(notes, "変更")


def _append(text: str) -> Callable[[str], str]:
    return lambda current: f"{current}\n## 追記\n\n{text}\n"


def _rewrite(text: str) -> Callable[[str], str]:
    return lambda current: current.replace("本文1", text)


def _adopt(notes: pathlib.Path, name: str = _AWI, storage: sync.Storage = _LOCAL, **options: Any) -> list[str]:
    return mutations.transition_entries(notes, action="adopt", filenames=[name], now=_NOW, storage=storage, **options)


def _answer(notes: pathlib.Path, text: str, **options: Any) -> None:
    assert uwi.answer_uwi(notes, filename=_UWI, answer=text, storage=_LOCAL, **options)


def _last_post(notes: pathlib.Path) -> str:
    post = uwi_thread.last_user_post(_path(notes, _UWI).read_text(encoding="utf-8"))
    assert post is not None
    return post.id


def _reply(notes: pathlib.Path, text: str) -> None:
    uwi_reply.reply_uwi(notes, filename=_UWI, body=text, read_post=_last_post(notes), storage=_LOCAL)


def _confirm(notes: pathlib.Path) -> None:
    current = _path(notes, _UWI).read_text(encoding="utf-8")
    assert uwi.confirm_reply(notes, filename=_UWI, expected_content=current, storage=_LOCAL)


def _settle(first: pathlib.Path, second: pathlib.Path) -> None:
    for notes in (first, second, first):
        sync.synchronize(notes)
    assert git.git_output(first, "rev-parse", "HEAD") == git.git_output(second, "rev-parse", "HEAD", "@{u}").splitlines()[0]
    assert not git.git_output(second, "status", "--porcelain")


def _item(notes: pathlib.Path, name: str = _AWI) -> tuple[str, str]:
    parsed = frontmatter.parse_frontmatter(_path(notes, name).read_text(encoding="utf-8"))
    assert parsed is not None
    return parsed[0]["state"], parsed[1]


def _copies(notes: pathlib.Path, name: str = _AWI) -> str:
    return "\n".join(_attachment(notes, name, copy).read_text(encoding="utf-8") for copy in conflict_copy.pending(notes, name))


@pytest.mark.parametrize("change", [_append("手元で見ていない追記"), _rewrite("手元で見ていない編集")], ids=["append", "edit"])
@pytest.mark.parametrize("edited", [True, False], ids=["edit-then-adopt", "adopt-only"])
def test_unseen_change_is_not_adopted(clones: _Clones, change: Callable[[str], str], edited: bool) -> None:
    first, second = clones
    _edit(first, change)
    if edited:
        _edit(second, _append("手元の追記"))
    _adopt(second)
    _edit(second, _append("別のWIの追記"), _OTHER)

    _settle(first, second)

    state, body = _item(first)
    assert state == "processing" and "手元で見ていない" in body
    assert "state: adopted" in _copies(first) and ("手元の追記" in _copies(first)) is edited
    assert "別のWIの追記" in _item(first, _OTHER)[1]


@pytest.mark.parametrize("sent", [True, False], ids=["copy-sent", "copy-unsent"])
def test_adoption_that_did_not_see_the_copy_is_undone(clones: _Clones, sent: bool) -> None:
    first, second = clones
    _edit(first, _rewrite("先の編集"))
    sync.synchronize(first)
    _edit(second, _rewrite("後の編集"))
    if sent:
        sync.synchronize(second)
    else:
        with sync.repo_lock(second):
            sync.pull_remote(second)
        assert conflict_copy.pending(second, _AWI)
    _adopt(first)

    _settle(first, second)

    state, body = _item(first)
    assert state == "processing" and "先の編集" in body and "後の編集" in _copies(first)


def test_unread_closing_reply_does_not_stay_behind_a_confirmed_report(clones: _Clones) -> None:
    first, second = clones
    _answer(first, "質問")
    _reply(first, "返事")
    _settle(first, second)
    _confirm(first)
    post = _last_post(second)
    dispositions = json.dumps({_UWI: {"artifact": "x", "post": post}})
    _adopt(second, _UWI, closing_reply="読まれていない一言", actor_is_agent=True, answer_dispositions=dispositions)

    _settle(first, second)

    parsed = frontmatter.parse_frontmatter(_path(first, _UWI).read_text(encoding="utf-8"))
    assert parsed is not None and "読まれていない一言" in parsed[1] and uwi_thread.has_unconfirmed_reply(parsed[0])


def test_unreadable_append_is_not_hidden_by_adoption(clones: _Clones) -> None:
    first, second = clones
    _edit(first, lambda text: text.replace("type: awi", "type: awi\n  bad: [") + "\n読まれていない追記\n")
    sync.synchronize(first)
    _adopt(second)

    _settle(first, second)

    assert _item(first)[0] == "processing"
    assert "読まれていない追記" in _copies(first) and "state: adopted" in _copies(first)


def test_revoked_approval_is_not_left_usable_by_a_use_elsewhere(clones: _Clones) -> None:
    first, second = clones
    request = {
        "request_id": "r1",
        "tool_name": "Bash",
        "cwd": "/w",
        "target_repo": "github.com/x/y",
        "scope": "count:3",
        "allow_choice": "許可する",
        "tool_input": {"command": "deploy"},
    }
    question = uwi_thread.QuestionInput(
        "実行するか",
        (uwi_thread.Choice("許可する"), uwi_thread.Choice("許可しない")),
        body=operation_approvals.request_display(request),
    )
    thread = uwi_thread.new_question_thread(question, now=_NOW).render()
    asked = _entry(thread, type="uwi", state="inbox", permission_request=json.dumps(request, ensure_ascii=False))
    _edit(first, lambda _: asked, _UWI)
    _answer(first, "許可する")
    _settle(first, second)

    def approval(notes: pathlib.Path) -> tuple[dict[str, Any], str, uwi_body.ApprovalParts]:
        parsed = frontmatter.parse_frontmatter(_path(notes, _UWI).read_text(encoding="utf-8"))
        assert parsed is not None
        parts = uwi_body.approval_parts(parsed[1])
        assert parts is not None
        return *parsed, parts

    def usable(notes: pathlib.Path) -> bool:
        metadata, _, (asked_text, answer, choices) = approval(notes)
        return operation_approvals.matches(metadata, asked_text, answer, request, choices=choices)

    assert usable(second)
    metadata, body, (asked_text, answer, choices) = approval(first)
    assert operation_approvals.consume(metadata, asked_text, answer, request, choices=choices)
    _edit(first, lambda _: frontmatter.serialize_frontmatter(metadata, body), _UWI)
    assert usable(first)
    _answer(second, "許可しない", edit_latest=True)

    _settle(first, second)

    assert not usable(first)


def test_user_answer_stays_visible_beside_an_agent_reply(clones: _Clones) -> None:
    first, second = clones
    _answer(first, "質問")
    _settle(first, second)
    _reply(first, "エージェントの返事")
    _answer(second, "ユーザーの回答")

    _settle(first, second)

    thread = uwi_thread.parse_or_none(_item(first, _UWI)[1])
    assert thread is not None and [post.body for post in thread.pending_user_posts()] == ["質問", "ユーザーの回答"]
    assert "エージェントの返事" in _copies(first, _UWI)


def test_reply_during_confirmation_stays_unconfirmed(clones: _Clones) -> None:
    first, second = clones
    _answer(first, "質問")
    _reply(first, "返事1")
    _settle(first, second)
    _reply(first, "読まれていない返事2")
    _confirm(second)

    _settle(first, second)

    parsed = frontmatter.parse_frontmatter(_path(first, _UWI).read_text(encoding="utf-8"))
    assert parsed is not None and parsed[0]["state"] == "inbox"
    assert "読まれていない返事2" in parsed[1] and uwi_thread.has_unconfirmed_reply(parsed[0])


@pytest.mark.parametrize("remover", ["upstream", "local"])
def test_change_beside_removal_keeps_every_attachment(
    clones: _Clones, remover: str, capsys: pytest.CaptureFixture[str]
) -> None:
    first, second = clones
    for name in ("history.md", "spec.txt"):
        _attachment(first, _AWI, name).write_text(f"{name}の中身\n", encoding="utf-8")
    git.commit_all(first, "添付")
    _settle(first, second)
    removing, changing = (first, second) if remover == "upstream" else (second, first)
    mutations.transition_entries(removing, action="remove", filenames=[_AWI], now=_NOW, storage=_LOCAL, force=True)
    assert not _attachment(removing, _AWI, "spec.txt").exists()
    _edit(changing, _append("消した側が見ていない追記"))

    _settle(first, second)

    assert "消した側が見ていない追記" in _item(first)[1]
    for name in ("history.md", "spec.txt"):
        assert _attachment(first, _AWI, name).read_text(encoding="utf-8") == f"{name}の中身\n"
    assert [copy.endswith("-deleted.md") for copy in conflict_copy.pending(first, _AWI)] == [True]
    capsys.readouterr()
    conflict_copy.warn_pending(first, _AWI)
    assert "もう一度消す" in capsys.readouterr().err


def test_removal_overtaken_while_sending_reports_failure(clones: _Clones, monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = clones

    def overtake() -> None:
        _edit(first, _append("先に届いた追記"))
        sync.synchronize(first)

    _push_before_commit(monkeypatch, git_sync, "commit_and_push", overtake)
    with pytest.raises(ActionableError, match=_AWI):
        mutations.transition_entries(
            second, action="remove", filenames=[_AWI], now=_NOW, storage=sync.DEFAULT_STORAGE, force=True
        )
    assert "先に届いた追記" in _item(second)[1]


def test_attachments_of_one_name_are_both_kept_and_named(clones: _Clones, capsys: pytest.CaptureFixture[str]) -> None:
    first, second = clones
    for notes, text in ((first, "先"), (second, "後")):
        _attachment(notes, _AWI, "image.txt").write_text(text, encoding="utf-8")
        _edit(notes, _append(f"{text}の図はimage.txt"))
    sync.synchronize(first)
    capsys.readouterr()

    path = f"attachments/{_AWI[:-3]}/image.txt"
    with pytest.raises(git_sync.DisplacedError, match=path) as failed, git_sync.undisplaced([path]):
        sync.synchronize(second)
    _settle(first, second)

    (copy,) = conflict_copy.pending(first, _AWI)
    assert copy.endswith("-image.txt") and copy in capsys.readouterr().err
    assert copy in failed.value.next_action and "atk wi detach" in failed.value.next_action
    assert _attachment(first, _AWI, "image.txt").read_text(encoding="utf-8") == "先"
    assert _copies(first) == "後" and "先の図" in _item(first)[1] and "後の図" in _item(first)[1]


def test_conflicting_history_is_refused_before_switching(clones: _Clones) -> None:
    first, second = clones
    path = f"attachments/{_AWI[:-3]}/history.md"
    _attachment(first, _AWI, "history.md").write_bytes(b"base\n")
    git.commit_all(first, "経緯")
    _settle(first, second)
    for notes, data in ((first, b"remote\n"), (second, b"local\n")):
        (notes / path).write_bytes(data)
        git.commit_all(notes, "経緯の書き換え")
    sync.synchronize(first)
    before = git.git_output(second, "rev-parse", "HEAD")
    with sync.repo_lock(second):
        git.run_git(second, "fetch")
        with pytest.raises(ActionableError, match=path):
            git_sync.integrate_upstream(second, refuse=[path])
    assert git.git_output(second, "rev-parse", "HEAD") == before
    assert (second / path).read_bytes() == b"local\n" and not conflict_copy.pending(second, _AWI)


def _push_before_commit(monkeypatch: pytest.MonkeyPatch, module: Any, name: str, act: Callable[[], None]) -> None:
    original = getattr(module, name)
    pending = [act]

    def interrupted(*args: Any, **options: Any) -> Any:
        if pending:
            pending.pop()()
        return original(*args, **options)

    monkeypatch.setattr(module, name, interrupted)


def test_adoption_overtaken_while_sending_reports_failure(clones: _Clones, monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = clones

    def overtake() -> None:
        _edit(first, _append("先に届いた追記"))
        sync.synchronize(first)

    _push_before_commit(monkeypatch, git_sync, "commit_and_push", overtake)
    with pytest.raises(ActionableError, match=_AWI) as failed:
        _adopt(second, storage=sync.DEFAULT_STORAGE)
    assert "atk wi detach" in failed.value.next_action

    _settle(first, second)
    assert _item(first)[0] == "processing" and "先に届いた追記" in _item(first)[1]


def test_resumed_integration_does_not_finish_an_adoption_undone_by_a_change_elsewhere(
    clones: _Clones, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    first, second = clones
    _adopt(second)
    _edit(first, _append("先に届いた追記"))
    sync.synchronize(first)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(second))
    state: dict[str, Any] = {"completed": [], "results": {}}
    record = {"record_path": str(tmp_path / "lane.json")}

    with pytest.raises(lane_integration_steps.IntegrationStepError, match="成立していない"):
        lane_integration_steps.integration_command(
            record, state, f"wis:{_AWI}:0", ["atk", "wi", "adopt", _AWI], second, timeout=None
        )

    assert not state["completed"] and _item(second)[0] == "processing"


def test_guarded_change_overtaken_while_sending_leaves_nothing(clones: _Clones) -> None:
    first, second = clones

    def overtake() -> None:
        _edit(first, _rewrite("先に届いた編集"))
        sync.synchronize(first)

    acts = [overtake]
    before = git.git_output(second, "rev-parse", "HEAD")
    with sync.repo_lock(second):
        path = _path(second, _AWI)
        path.write_text(_rewrite("今回の編集")(path.read_text(encoding="utf-8")), encoding="utf-8")
        original = sync.run_git

        def run_git(args: list[str], cwd: pathlib.Path, **options: Any) -> None:
            if args[0] == "push" and acts:
                acts.pop()()
            original(args, cwd, **options)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(sync, "run_git", run_git)
            with pytest.raises(ActionableError, match=_AWI):
                sync.commit_guarded(second, "今回の変更", [f"2026/12/{_AWI}"], lambda: None)
    assert git.git_output(second, "rev-parse", "HEAD") == before

    _settle(first, second)
    assert "先に届いた編集" in _item(second)[1] and not conflict_copy.pending(second, _AWI)


def test_confirmation_and_automatic_adoption_wait_for_the_copy(clones: _Clones) -> None:
    first, _ = clones
    _answer(first, "質問")
    _reply(first, "返事")
    copy = _attachment(first, _UWI, "conflict-0123456789ab.md")
    copy.write_text("写し", encoding="utf-8")
    git.commit_all(first, "写し")
    _confirm(first)
    assert _item(first, _UWI)[0] == "inbox"

    question = uwi_thread.QuestionInput(
        uwi_thread.POST_APPROVAL_QUESTION,
        tuple(uwi_thread.Choice(choice) for choice in uwi.POST_APPROVAL_CHOICES),
    )
    thread = uwi_thread.new_question_thread(question, now=_NOW).render()
    asked = _entry(thread, type="uwi", state="inbox", question_type="post-approval")
    _edit(first, lambda _: asked, _UWI)
    _answer(first, uwi.POST_APPROVAL_CHOICES[0])
    assert _item(first, _UWI)[0] == "inbox"
    copy.unlink()
    _edit(first, lambda _: asked, _UWI)
    _answer(first, uwi.POST_APPROVAL_CHOICES[0])
    assert _item(first, _UWI)[0] == "adopted"


def test_first_settings_keep_the_earlier_host_and_other_changes(clones: _Clones) -> None:
    first, second = clones
    name = config_settings.SHARED_SETTINGS_FILENAME
    for notes, settings in ((first, {"a": "先", "b": "1"}), (second, {"a": "後", "b": "2"})):
        (notes / name).write_text(json.dumps(settings), encoding="utf-8")
        git.commit_all(notes, config_settings.SHARED_SETTINGS_MIGRATION_MESSAGE)
    (second / name).write_text(json.dumps({"a": "後", "b": "2", "c": "3"}), encoding="utf-8")
    git.commit_all(second, "設定を足す")
    _edit(second, _append("WIの追記"))

    _settle(first, second)

    assert json.loads((first / name).read_text(encoding="utf-8")) == {"a": "先", "b": "1", "c": "3"}
    assert "WIの追記" in _item(first)[1]


def test_copies_are_shown_until_they_are_removed(
    clones: _Clones, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    first, second = clones
    for notes, text in ((first, "先"), (second, "後")):
        _edit(notes, _rewrite(text))
        (notes / "plans").mkdir()
        (notes / "plans/memo.md").write_text(text, encoding="utf-8")
        git.commit_all(notes, "計画")
    sync.synchronize(first)
    with pytest.raises(git_sync.DisplacedError) as failed, git_sync.undisplaced([_AWI, "plans/memo.md"]):
        sync.synchronize(second)
    assert _AWI in failed.value.reason and "plans/memo.md" in failed.value.reason
    _settle(first, second)
    (other,) = (first / "conflicts").glob("*/plans/memo.md")
    assert (other.read_text(encoding="utf-8"), (first / "plans/memo.md").read_text(encoding="utf-8")) == ("後", "先")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(first))
    monkeypatch.setattr(background_sync, "schedule", lambda _notes: None)

    def listed() -> tuple[list[dict[str, Any]], str, str]:
        capsys.readouterr()
        texts = []
        for option in ("--jsonl", "--no-jsonl"):
            with pytest.raises(SystemExit, match="0"):
                atk.main(["wi", "list", "--target-repo=all", option], home=tmp_path)
            texts.append(capsys.readouterr())
        return [json.loads(line) for line in texts[0].out.splitlines()], texts[1].out, texts[1].err

    rows, text, err = listed()
    (copy,) = conflict_copy.pending(first, _AWI)
    shown = {row["filename"]: row.get("conflict_copies") for row in rows if "filename" in row}
    assert shown[_AWI] == [copy] and shown[_OTHER] is None
    assert text.count("conflict_copies=1") == 1 and str(other.relative_to(first)) in err
    _attachment(first, _AWI, copy).unlink()
    other.unlink()
    _, text, err = listed()
    assert "conflict_copies" not in text and "conflicts/" not in err


@pytest.mark.parametrize(
    ("prepare", "expected"),
    [
        pytest.param([("rm", _AWI)], {_OTHER, _UWI}, id="stage済みの削除"),
        pytest.param([("mv", _AWI, "20261201-000000-009.md")], {"20261201-000000-009.md", _OTHER, _UWI}, id="改名"),
        pytest.param([("add", "new.md"), ("unlink", "new.md")], {_AWI, _OTHER, _UWI}, id="stageの後に消したファイル"),
        pytest.param([("unlink", _AWI)], {_OTHER, _UWI}, id="作業ツリーだけの削除"),
        pytest.param([("write", "20261201-000000-009.md")], {"20261201-000000-009.md", _AWI, _OTHER, _UWI}, id="未追跡の追加"),
    ],
)
def test_one_external_commit_sends_every_change(clones: _Clones, prepare: list[tuple[str, ...]], expected: set[str]) -> None:
    first, _ = clones
    for operation, *names in prepare:
        if operation in ("add", "write"):
            _path(first, names[0]).write_text(_entry(_BODY), encoding="utf-8")
        if operation == "unlink":
            _path(first, names[0]).unlink()
        elif operation != "write":
            git.run_git(first, operation, *(f"2026/12/{name}" for name in names))
    mutations.commit_entries(first)
    assert not git.git_output(first, "status", "--porcelain")
    sent = git.git_output(first, "ls-tree", "-r", "--name-only", "@{u}", "2026/12/").splitlines()
    assert {pathlib.PurePath(path).name for path in sent} == expected
