import dataclasses
import datetime
import pathlib
import re
import time

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import place
from agent_toolkit._atk.loop import replied_wis, snapshot, supervisor_lines
from agent_toolkit._atk.loop.selection_test import Run, _change, _name, _next, _wis
from agent_toolkit._atk.loop.selection_test import _notes as _notes
from agent_toolkit._atk.loop.selection_test import _run as _run
from agent_toolkit._atk.wi import frontmatter, lease, sync, uwi, uwi_reply, uwi_thread
from agent_toolkit._atk.wi.layout import entry_path
from agent_toolkit._atk.wi.mutations import transitions
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import session_registry, user_utterance, work_holder
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.wi_bodies import question_json
from agent_toolkit._testing.wi_entry_files import HELD_LEASE
from agent_toolkit.atk_test import _write_awi_file

_LOCAL = sync.Storage(local_only=True)
_UWI = _name(1)
_COMMAND = f"atk agents start --role user-reply --param 発話='UWI {_UWI}' --label user-reply-20261201-000000-001"


@dataclasses.dataclass
class Thread:
    notes: pathlib.Path

    @property
    def text(self) -> str:
        return entry_path(self.notes, _UWI).read_text(encoding="utf-8")

    def ask(self, **metadata: object) -> None:
        question, _extra, _type = uwi_thread.question_input_from_json(question_json("どちらにしますか？", ("A", "B")))
        data = {"state": "inbox", "type": "uwi", "target_repo": "github.com/example/foo", "question_type": "choice", **metadata}
        path = entry_path(self.notes, _UWI)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(frontmatter.serialize_frontmatter(data, uwi_thread.new_question_thread(question).render()), "utf-8")

    def answer(self, body: str) -> None:
        assert uwi.answer_uwi(self.notes, filename=_UWI, answer=body, storage=_LOCAL)

    def reply(self, body: str) -> None:
        post = uwi_thread.last_user_post(self.text)
        assert post is not None
        uwi_reply.reply_uwi(self.notes, filename=_UWI, body=body, read_post=post.id, storage=_LOCAL)


@pytest.fixture(name="thread")
def _thread(notes: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> Thread:
    git_repository.init_repository(notes, commit_message="キュー")
    monkeypatch.setattr(lease, "guard", lambda *_args, **_kwargs: None)
    return Thread(notes)


def test_a_written_reply_shows_the_launch_command_and_a_choice_does_not(thread: Thread, run: Run) -> None:
    thread.ask()
    thread.answer("A")
    table = run("candidates")
    assert _UWI in table.partition("## すぐ処置するもの")[2]
    assert user_utterance.ROLE not in table

    thread.answer("何を言っているか分からない")
    assert run("candidates").count(_COMMAND) == 1


def test_a_reply_after_the_uwi_was_closed_shows_the_same_command(thread: Thread, run: Run) -> None:
    thread.ask()
    thread.answer("なぜ？")
    _change(thread.notes, _UWI, "state: inbox\n", "state: adopted\n")
    assert _UWI not in run("candidates")

    thread.answer("答えになっていない")
    assert run("candidates").count(_COMMAND) == 1


def test_reply_classification_is_shared_by_the_visible_candidates(thread: Thread, run: Run) -> None:
    thread.ask()
    thread.answer("なぜ？")
    entry_path(thread.notes, _name(2)).write_text(thread.text, "utf-8")
    table = run("candidates")
    assert table.count("すぐ答えられる質問") == 1
    assert all(f"atk wi start-processing {name}" in table for name in (_UWI, _name(2)))


def test_glatasks_notice_correction_goes_to_reply_handler(thread: Thread, run: Run) -> None:
    thread.ask(source="glatasks", question_type="report")
    path = entry_path(thread.notes, _UWI)
    data, _ = frontmatter.parse_frontmatter(thread.text) or ({}, "")
    path.write_text(
        frontmatter.serialize_frontmatter(data, uwi_thread.new_report_thread("# 提案\n\n試します。").render()), "utf-8"
    )
    folder = thread.notes / "attachments" / path.stem
    folder.mkdir(parents=True)
    (folder / "task.md").write_text("要求の全文", "utf-8")
    thread.answer("対象を直して")
    notice = supervisor_lines.item_line({"id": "uwi-a", "uwi_answered": _UWI, "target_repo": "github.com/example/foo"})
    for guidance in (notice, run("candidates")):
        assert _COMMAND in guidance and "報告への訂正は通常の返事" in guidance
        assert "関連する作業へ反映" in guidance
        assert "`source: glatasks`の質問型で要求の全文が添付済みなら" in guidance


@pytest.mark.parametrize("outcome", ["declined", "investigated", "asked"])
def test_only_one_host_can_claim_a_reply_before_launch(
    outcome: str,
    notes: pathlib.Path,
    run: Run,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    remote = git_repository.init_bare_repository(tmp_path / "remote.git")
    git_repository.init_repository(notes, initial_branch="main", origin=str(remote), commit_message="キュー")
    thread = Thread(notes)
    thread.ask(**({"source": "glatasks"} if outcome == "investigated" else {}))
    thread.answer("なぜ？")
    git_repository.run_git(notes, "push", "-u", "origin", "main")
    other = tmp_path / "other"
    git_repository.run_git(tmp_path, "clone", str(remote), str(other))
    notice = supervisor_lines.item_line({"id": "uwi-a", "uwi_answered": _UWI, "target_repo": "github.com/example/foo"})
    table = run("candidates")
    for guidance in (notice, table):
        before, launch, after = guidance.partition(_COMMAND)
        assert launch and f"`atk wi start-processing {_UWI}`" in before
        assert f"`atk wi return-to-inbox {_UWI}`" in after

    def execute(host: pathlib.Path, session: str, action: str, *args: str) -> int:
        monkeypatch.setattr(place, "current", lambda: place.Place(host.name))
        monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(host))
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", session)
        monkeypatch.setenv("CLAUDECODE", "1")
        with pytest.raises(SystemExit) as result:
            scope = [] if action == "attach" else ["--target-repo", "github.com/example/foo"]
            atk.main(["wi", action, _UWI, *args, *scope], home=tmp_path)
        return int(result.value.code or 0)

    assert execute(notes, "sup", "start-processing") == 0
    assert "state: inbox" in Thread(other).text
    assert execute(other, "second", "start-processing") != 0
    assert "この会話はその所有を持たない" in capsys.readouterr().err
    if outcome == "investigated":
        report = tmp_path / "report.md"
        report.write_text("要求の全文と調査結果", "utf-8")
        assert execute(notes, "sup", "attach", str(report)) == 0
    elif outcome == "asked":
        question, _, _ = uwi_thread.question_input_from_json(question_json("どこを直しますか？", ("入口", "出口")))
        post = uwi_thread.last_user_post(thread.text)
        assert post is not None
        with monkeypatch.context() as context:
            context.delenv("CLAUDECODE")
            context.delenv("CLAUDE_CODE_SESSION_ID")
            uwi_reply.reply_uwi(notes, filename=_UWI, body=question.body, question=question, read_post=post.id)
    assert execute(notes, "sup", "return-to-inbox") == 0
    assert "state: inbox" in thread.text
    assert (_COMMAND in run("candidates")) == (outcome != "asked")
    assert execute(other, "second", "start-processing") == 0
    if outcome == "asked":
        capsys.readouterr()
        assert execute(other, "second", "show") == 0
        assert "どこを直しますか？" in capsys.readouterr().out
        assert execute(other, "second", "return-to-inbox") == 0
        assert _COMMAND not in run("candidates")
        Thread(other).answer("入口の仕様を調べてください")
        assert _COMMAND in run("candidates")
        for guidance in (notice, table):
            assert "回答待ち" in guidance and "発話の理解" in guidance
            assert (
                guidance.index("atk wi start-processing") < guidance.index(f"`atk wi show {_UWI}`") < guidance.index(_COMMAND)
            )
        return
    if outcome == "investigated":
        capsys.readouterr()
        assert execute(other, "second", "show") == 0
        assert "添付: report.md" in capsys.readouterr().out
        assert table.index("atk wi start-processing") < table.index(f"atk wi show {_UWI}") < table.index(_COMMAND)
        return
    monkeypatch.setenv("AGENT_TOOLKIT_OWNER_SESSION", "second")
    assert execute(other, "reply", "start-processing") == 0
    assert lease.current_leases(other, [_UWI])[_UWI].session == "reply"


@pytest.mark.parametrize("ending", ["processing", "released"])
def test_a_uwi_acknowledged_by_an_ended_delegate_stays_in_the_table(
    thread: Thread, run: Run, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    thread.ask()
    thread.answer("なぜ？")
    if ending == "processing":
        _change(thread.notes, _UWI, "state: inbox\n", "state: processing\n")
        thread.reply("受け取りました。原因を調べます。")
    else:
        monkeypatch.setattr(lease, "_supervisor_state", lambda: ("sup", True))
        owner = lease.Owner(
            "a" * 32, lease.host_name(), lease.Kind.DELEGATE, "ended", None, datetime.datetime.now(datetime.UTC)
        )
        parsed = frontmatter.parse_frontmatter(thread.text)
        assert parsed is not None
        data = parsed[0] | {"state": "processing", "owner": owner.to_frontmatter()}
        entry_path(thread.notes, _UWI).write_text(frontmatter.serialize_frontmatter(data, parsed[1]), "utf-8")
        thread.reply("受け取りました。原因を調べます。")
        git_repository.commit_all(thread.notes, "受け取り")
        observer = lease.Observer(
            lease.host_name(),
            frozenset(),
            lambda _session: work_holder.Answer(work_holder.State.ENDED, None, session_registry.Phase.MISSING),
        )
        result = lease.reconcile(thread.notes, now=datetime.datetime.now(datetime.UTC), observer=observer)
        assert result is not None and len(result.released) == 1
        assert "state: inbox" in thread.text
    assert run("candidates").count(_COMMAND) == 1

    text = thread.text.replace("state: processing", "state: adopted").replace("state: inbox", "state: adopted")
    entry_path(thread.notes, _UWI).write_text(text, "utf-8")
    assert _UWI not in run("candidates")


@pytest.mark.parametrize(
    ("marks", "unfinished"),
    [({"state": "processing"}, True), ({"next_step_missing": True}, True), ({}, False)],
)
def test_a_report_acknowledging_a_message_stays_until_the_final_answer(
    thread: Thread, run: Run, marks: dict[str, object], unfinished: bool
) -> None:
    data = {"state": "inbox", "type": "uwi", "target_repo": "github.com/example/foo", "question_type": "report", **marks}
    report = uwi_thread.new_report_thread("受け取りました。原因を調べます。\n\n発話の元: WI 20261227-125000-001.md")
    path = entry_path(thread.notes, _UWI)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(frontmatter.serialize_frontmatter(data, report.render()), "utf-8")
    assert run("candidates").count(_COMMAND) == int(unfinished)

    def confirm() -> None:
        transitions.transition_entries(
            thread.notes, action="adopt", filenames=[_UWI], now=datetime.datetime.now(), storage=_LOCAL
        )

    if unfinished:
        with pytest.raises(WebInputError):
            confirm()
        transitions.transition_entries(
            thread.notes,
            action="adopt",
            filenames=[_UWI],
            now=datetime.datetime.now(),
            storage=_LOCAL,
            actor_is_agent=True,
            closing_reply="原因は設定の誤りです。",
        )
    else:
        confirm()
    assert "state: adopted" in thread.text
    assert _UWI not in run("candidates")


@pytest.mark.parametrize("change", [("state: inbox\n", "state: processing\n"), ("type: awi\n", "type: awi\ndetailed: true\n")])
def test_a_started_or_detailed_wi_is_not_new_from_the_user(notes: pathlib.Path, run: Run, change: tuple[str, str]) -> None:
    written = _name(2)
    _write_awi_file(notes, written, body="# なぜ止まっている？\n\n本文")
    _change(notes, written, *change)
    assert "ユーザーへの応答を確認する新しいWI" not in run("candidates")


@pytest.mark.parametrize("source", [None, "human", "user"])
def test_a_wi_written_by_the_user_is_pointed_out_once_per_body(notes: pathlib.Path, run: Run, source: str | None) -> None:
    written, delegated = _name(2), _name(3)
    _write_awi_file(notes, written, body="# なぜ止まっている？\n\n本文")
    if source:
        _change(notes, written, "type: awi\n", f"type: awi\nsource: {source}\n")
    _write_awi_file(notes, delegated)
    _change(notes, delegated, "type: awi\n", "type: awi\nsource: intervene\n")
    heading = f"対象: {written}\n"
    first = run("candidates")
    assert heading in first and first.count(f"--role {user_utterance.ROLE} --param 発話='WI <ファイル名>'") == 1
    assert "atk wi start-processing" not in first.partition(heading)[2].splitlines()[0]
    assert "ユーザーへの応答を確認する新しいWI" not in run("candidates")
    _change(notes, written, "本文", "まだ直っていない")
    assert heading in run("candidates")


@pytest.mark.parametrize("closed", [False, True])
def test_a_wi_already_answered_on_another_host_is_not_offered_again(notes: pathlib.Path, run: Run, closed: bool) -> None:
    git_repository.init_repository(notes, commit_message="キュー")
    git_repository.run_git(notes, "config", "submodule.recurse", "true")
    answered, waiting = _name(2), _name(3)
    for name in (answered, waiting):
        _write_awi_file(notes, name, body="# なぜ止まっている？\n\n本文")
    git_repository.commit_all(notes, "要望")
    state = {"state": "adopted"} if closed else {"state": "processing"}
    data = {**state, "type": "uwi", "target_repo": "github.com/example/foo", "question_type": "report"}
    report = uwi_thread.new_report_thread(f"調べます。{waiting}ではありません。\n\n発話の元: WI {answered}")
    entry_path(notes, _UWI).write_text(frontmatter.serialize_frontmatter(data, report.render()), "utf-8")
    git_repository.commit_all(notes, "受け取り")

    table = run("candidates")
    assert f"対象: {waiting}\n" in table
    assert "作業の完了を待たずに答える問い・是正・調査が要る提案が本文にあれば:" in table
    assert (answered in table.partition("## 割り当ての列")[2]) == closed

    _change(notes, answered, "本文", "まだ直っていない")
    git_repository.commit_all(notes, "書き換え")
    assert f"対象: {answered}\n" in run("candidates")

    if closed:
        path = entry_path(notes, _UWI)
        wi = entry_path(notes, answered)
        _change(notes, _UWI, "state: adopted", "state: processing")
        git_repository.commit_all(notes, "再開")
        assert not replied_wis.find(notes, [wi])
        reply = uwi_thread.agent_post(f"追記を調べます。\n\n発話の元: WI {answered}", kind=uwi_thread.KIND_REPLY)
        updated, _ = uwi_thread.add_agent_post(path.read_text("utf-8"), reply, read_post=None)
        path.write_text(updated, "utf-8")
        git_repository.commit_all(notes, "追記への返事")
        assert replied_wis.find(notes, [wi]) == {answered}
        _change(notes, answered, "まだ直っていない", "もう一つ質問")
        git_repository.commit_all(notes, "次の発話")
        assert not replied_wis.find(notes, [wi])


@pytest.mark.parametrize("ending", ["adopted", "inbox"])
def test_a_wi_is_not_assigned_while_a_delegate_is_replying_to_it(notes: pathlib.Path, run: Run, ending: str) -> None:
    asked, behind, untouched, merging = map(_name, range(2, 6))
    for name in (asked, behind, untouched, merging):
        _write_awi_file(notes, name, body="# なぜ止まっている？\n\n本文")
    _change(notes, asked, "type: awi\n", "type: awi\npriority: high\n")
    _change(notes, behind, "type: awi\n", f"type: awi\ndepends_on: [{asked}]\n")
    _change(notes, merging, "type: awi\n", "type: awi\nmerge_branch: feat/done\n")

    def assert_offered() -> None:
        table = run("candidates")
        assert _wis(_next(table)) == [asked, behind, untouched]
        assert "一括着手可1件" in table and "先行の処理待ち:" not in table
        queue = snapshot.scan_queue(notes, time.time(), snapshot.scan_entries(notes))
        assert queue is not None and queue["unassigned"] is not None
        assert queue["unassigned"]["通常"]["count"] == 2 and asked in queue["high"] and asked in queue["neglect_candidates"]

    assert_offered()

    owner = HELD_LEASE.rstrip("\n")
    report = uwi_thread.new_report_thread(f"調べます。\n\n発話の元: WI {asked}\n発話の元: WI {merging}")
    metadata = f"state: processing\n{owner}\ntype: uwi\ntarget_repo: github.com/example/foo\nquestion_type: report"
    entry_path(notes, _UWI).write_text(f"---\n{metadata}\n---\n\n{report.render()}", "utf-8")
    table = run("candidates")
    assert f"他のセッションが処理中: {_UWI}\n" in table
    assert _wis(_next(table)) == [untouched]
    assert "未割当2件、先行の処理待ち2件、" in table and f"先行の処理待ち: 2件（先行: {_UWI}）" in table
    assert merging in table.partition("## すぐ処置するもの")[2], "取り込みを待つだけの変更は止めない"
    queue = snapshot.scan_queue(notes, time.time(), snapshot.scan_entries(notes))
    assert queue is not None and queue["unassigned"] is not None
    assert queue["unassigned"]["通常"] == {"count": 1, "oldest": untouched}
    assert asked not in queue["high"] and asked not in queue["neglect_candidates"]

    _change(notes, _UWI, f"state: processing\n{owner}\n", f"state: {ending}\n")
    assert_offered()


def test_a_new_reply_report_is_already_processing_when_another_host_first_sees_it(
    notes: pathlib.Path, run: Run, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = git_repository.init_bare_repository(tmp_path / "remote.git")
    git_repository.init_repository(notes, initial_branch="main", origin=str(remote), commit_message="キュー")
    asked = _name(2)
    _write_awi_file(notes, asked, body="# なぜ止まっている？\n\n本文")
    git_repository.commit_all(notes, "要望")
    git_repository.run_git(notes, "push", "-u", "origin", "main")
    other = tmp_path / "other"
    git_repository.run_git(tmp_path, "clone", str(remote), str(other))
    before = git_repository.run_git(other, "rev-parse", "HEAD").stdout.strip()
    assert _wis(_next(run("candidates"))) == [asked]

    role = pathlib.Path(atk.__file__).parents[1] / "skills/delegate/roles/user-reply.subagent.md"
    (command,) = re.findall(r"^ *atk (wi add --type=uwi .+)$", role.read_text("utf-8"), re.MULTILINE)
    draft = tmp_path / "report.md"
    draft.write_text(
        f"# 報告: 止まっている理由\n\n## 発話の理解\n\n- 質問: 理由を尋ねている。\n\n発話の元: WI {asked}\n", "utf-8"
    )
    for placeholder, value in {"<WI名>": asked, "<宛先>": "github.com/example/foo", "<原稿>": str(draft)}.items():
        command = command.replace(placeholder, value)
    with monkeypatch.context() as context:
        context.setattr(place, "current", lambda: place.Place(other.name))
        context.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(other))
        context.setenv("CLAUDE_CODE_SESSION_ID", "reply")
        context.setenv("CLAUDECODE", "1")
        for argv in (command.split(), ["wi", "commit"]):
            with pytest.raises(SystemExit) as result:
                atk.main(argv, home=tmp_path)
            assert not result.value.code

    git_repository.run_git(notes, "pull")
    (report,) = (path for path in notes.glob("[0-9]*/[0-9]*/*.md") if path.name != asked)
    log = ("log", "--reverse", "--format=%H", f"{before}..HEAD", "--", str(report.relative_to(notes)))
    first = git_repository.run_git(notes, *log).stdout.split()[0]
    assert "\nstate: processing\n" in git_repository.run_git(notes, "show", f"{first}:{report.relative_to(notes)}").stdout
    assert f"--wi {asked}" not in run("candidates")
