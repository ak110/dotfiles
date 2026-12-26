import json
import pathlib
import subprocess
import time
import types

import pytest

from agent_toolkit._atk.wi import background_sync, entries, snapshot
from agent_toolkit._atk.wi.constants import WI_STATES
from agent_toolkit._common import session_state, uwi_watch
from agent_toolkit._hooks import posttooluse, process_wi_notifications, uwi_completion
from agent_toolkit._testing import git_repository, isolation
from agent_toolkit._testing.output_policy_support import assert_output_policy

_SESSION = "circuit-session"
_SENDER = "originating-session"
_REPO = "github.com/test/repo"


def _save(notes: pathlib.Path, number: int, *, repository: str = _REPO, uwi: bool = False, answer: str = "") -> str:
    name = f"20261101-000000-{number:03d}.md"
    path = notes / "2026" / "11" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    extra = f"submitter_session: {_SENDER}\n" if uwi else ""
    body = f"## 質問\n\n本文\n\n## 回答\n\n{answer}" if uwi else "## 反映内容と反映先\n\n本文\n"
    path.write_text(
        f"---\ntype: {'uwi' if uwi else 'awi'}\nstate: inbox\ntarget_repo: {repository}\n"
        f"{extra}---\n\n# 題名{number}\n\n{body}",
        encoding="utf-8",
    )
    return name


def _commit(notes: pathlib.Path) -> None:
    git_repository.run_git(notes, "add", "2026")
    git_repository.run_git(notes, "commit", "-m", "保存")


def _record_start(notes: pathlib.Path) -> None:
    _commit(notes)
    initial = tuple(entries.iter_entries(notes, WI_STATES, None, archive_states=()))
    assert snapshot.record_list_start(
        notes,
        initial,
        configured_start=lambda: ([(_REPO, None)], snapshot.identifiers(initial)),
        candidate_list=True,
        output=None,
        configured_output=False,
    )


def _receive_answer(session: str) -> str:
    notice = uwi_completion.build_notice(session)
    if notice is None:
        return ""
    uwi_completion.finish_notice(session, notice.receipt)
    return notice.text


def _direct_notes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, session: str) -> pathlib.Path:
    notes = git_repository.init_repository(tmp_path / "notes")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", session)
    assert session_state.update_state(session, session_state.set_process_wi_invoked)
    return notes


def test_process_wi_notifies_new_processable_work_once(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = git_repository.init_repository(tmp_path / "notes")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", _SESSION)
    assert session_state.update_state(_SESSION, session_state.set_process_wi_invoked)
    original = _save(notes, 1)
    answered_elsewhere = _save(notes, 2, uwi=True)
    missing_submitter = _save(notes, 3, uwi=True)
    _record_start(notes)
    assert process_wi_notifications.build_notice(_SESSION) is None
    foreign = _save(notes, 4, repository="github.com/test/other")
    added = _save(notes, 5)
    assert uwi_watch.add(_SENDER, [answered_elsewhere])
    _save(notes, 2, uwi=True, answer="回答\n")
    _save(notes, 3, uwi=True, answer="別ホストからの回答\n")
    _commit(notes)
    assert answered_elsewhere in _receive_answer(_SENDER)
    payload = json.dumps({"session_id": _SESSION, "tool_name": "Read", "tool_input": {}, "tool_response": "取得した本文"})
    assert posttooluse.main(payload) == 0
    rendered = capsys.readouterr().out
    notice = json.loads(rendered)["hookSpecificOutput"]["additionalContext"]
    assert added in notice and "題名5" in notice and missing_submitter in notice
    assert all(name not in notice for name in (original, foreign, answered_elsewhere))

    def unexpected_scan(*_args: object, **_kwargs: object) -> None:
        pytest.fail("変更の目印が同じままキューを走査した")

    monkeypatch.setattr(process_wi_notifications.queue_changes, "scan", unexpected_scan)
    assert process_wi_notifications.build_notice(_SESSION) is None


def test_reset_queue_scope_discards_late_delivery() -> None:
    assert session_state.update_state(_SESSION, session_state.set_process_wi_invoked)
    state = session_state.read_state(_SESSION)
    receipt = json.dumps(
        {
            "scope": [True, state[session_state.PROCESS_WI_STARTED_AT_KEY]],
            "before": dict.fromkeys(("notes", "index_path", "stamp", "pending_answers")),
            "updates": {"notes": "/queued", "stamp": "old"},
            "ids": ["awi:old.md"],
        }
    )

    def reset(state: dict) -> dict:
        state[session_state.PROCESS_WI_STATE_KEY] = False
        process_wi_notifications.clear(state)
        return state

    assert session_state.update_state(_SESSION, reset)
    with pytest.raises(OSError, match="送達を記録できない"):
        process_wi_notifications.finish_notice(_SESSION, receipt)
    assert "process_wi_change_notifications" not in session_state.read_state(_SESSION)


@pytest.mark.parametrize("sender_action", ["exit", "receive", "receive_then_exit"])
def test_circuit_rechecks_suppressed_answer_without_scanning_queue(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, sender_action: str
) -> None:
    notes = _direct_notes(tmp_path, monkeypatch, _SESSION)
    answered = _save(notes, 1, uwi=True)
    _record_start(notes)
    assert uwi_watch.add(_SENDER, [answered])
    _save(notes, 1, uwi=True, answer="回答\n")
    _commit(notes)
    living = {_SENDER}
    monkeypatch.setattr(process_wi_notifications.session_activity, "living_root_session_ids", lambda: frozenset(living))
    assert process_wi_notifications.build_notice(_SESSION) is None

    def unexpected_scan(*_args: object, **_kwargs: object) -> None:
        pytest.fail("変更の目印が同じままキューを走査した")

    monkeypatch.setattr(process_wi_notifications.queue_changes, "scan", unexpected_scan)
    assert process_wi_notifications.build_notice(_SESSION) is None
    if sender_action == "exit":
        living.clear()
        notice = process_wi_notifications.build_notice(_SESSION)
        assert notice is not None and answered in notice.text.body and "題名1" in notice.text.body
        process_wi_notifications.finish_notice(_SESSION, notice.receipt)
    elif sender_action == "receive":
        assert answered in _receive_answer(_SENDER)
        assert process_wi_notifications.build_notice(_SESSION) is None
    else:

        def exit_after_receiving() -> frozenset[str]:
            assert answered in _receive_answer(_SENDER)
            return frozenset()

        monkeypatch.setattr(process_wi_notifications.session_activity, "living_root_session_ids", exit_after_receiving)
        assert process_wi_notifications.build_notice(_SESSION) is None
        monkeypatch.setattr(process_wi_notifications.session_activity, "living_root_session_ids", frozenset)
    living.clear()
    assert process_wi_notifications.build_notice(_SESSION) is None


@pytest.mark.usefixtures("leaf_git_commands")
def test_other_clone_is_notified_after_detached_fetch(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    remote = git_repository.init_bare_repository(tmp_path / "origin.git")
    writer = git_repository.init_repository(tmp_path / "writer", initial_branch="main", origin=str(remote))
    _save(writer, 1)
    _commit(writer)
    git_repository.run_git(writer, "push", "-u", "origin", "main")
    notes = tmp_path / "reader"
    git_repository.run_git(tmp_path, "clone", str(remote), str(notes))
    background_sync.explicit_sync_finished(notes)
    fetched = background_sync.read_status(notes)["last_fetch"]
    assert isinstance(fetched, (float, int))
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", _SESSION)
    assert session_state.update_state(_SESSION, session_state.set_process_wi_invoked)
    isolation.allow_owned_background_sync(monkeypatch, tmp_path)
    initial = tuple(entries.iter_entries(notes, WI_STATES, None, archive_states=()))
    assert snapshot.record_list_start(
        notes,
        initial,
        configured_start=lambda: ([(_REPO, None)], snapshot.identifiers(initial)),
        candidate_list=True,
        output=None,
        configured_output=False,
    )
    remote_item = _save(writer, 2)
    _commit(writer)
    git_repository.run_git(writer, "push", "origin", "main")
    worker = []
    original_popen = subprocess.Popen

    def observe(*args, **kwargs):
        process = original_popen(*args, **kwargs)
        if args and background_sync.__name__ in args[0]:
            worker.append(process)
        return process

    monkeypatch.setattr(subprocess, "Popen", observe)
    now = fetched + 59
    monkeypatch.setattr(process_wi_notifications, "time", types.SimpleNamespace(time=lambda: now))
    assert process_wi_notifications.build_notice(_SESSION) is None
    assert not worker
    now = fetched + 60
    assert process_wi_notifications.build_notice(_SESSION) is None
    assert len(worker) == 1
    process = worker[0]
    try:
        assert process.wait(timeout=30) == 0
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    now = time.time()
    notice = process_wi_notifications.build_notice(_SESSION)
    assert notice is not None and remote_item in notice.text.body
    assert len(worker) == 1


@pytest.mark.parametrize("source", ["implement", "session-review", "process-wi"])
def test_circuit_distinguishes_merge_awi_in_immediate_notice(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    notes = _direct_notes(tmp_path, monkeypatch, _SESSION)
    _save(notes, 1)
    _record_start(notes)
    merge_name = _save(notes, 2)
    merge_path = notes / "2026" / "11" / merge_name
    merge_path.write_text(
        merge_path.read_text(encoding="utf-8").replace(
            "state: inbox\n", f"state: inbox\nsource: {source}\nmerge_branch: feat/x\n"
        ),
        encoding="utf-8",
    )
    normal_name = _save(notes, 3)
    _commit(notes)
    notice = process_wi_notifications.build_notice(_SESSION)
    assert notice is not None
    assert f"取り込み前のマージ用AWI（取り込みだけで完了・割当停止対象外） 1件（{_REPO}）: {merge_name}" in notice.text.body
    assert f"処理可能な新着AWI 1件（{_REPO}）: {normal_name}" in notice.text.body


def _deliver(capsys: pytest.CaptureFixture[str]) -> str:
    payload = json.dumps({"session_id": _SESSION, "tool_name": "Read", "tool_input": {}, "tool_response": "取得した本文"})
    assert posttooluse.main(payload) == 0
    rendered = capsys.readouterr().out
    return json.loads(rendered)["hookSpecificOutput"]["additionalContext"] if rendered.strip() else ""


def test_new_wi_notice_groups_kind_and_repository_and_shortens_repeated_guidance(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = _direct_notes(tmp_path, monkeypatch, _SESSION)
    _save(notes, 9)
    _record_start(notes)
    first_names = [_save(notes, 1), _save(notes, 2)]
    _commit(notes)
    first = _deliver(capsys)
    body = first.split("\n", 1)[1].rsplit("\n", 1)[0]
    assert_output_policy("wi_queue_first", body)
    assert body.count(_REPO) == 1 and all(name in body for name in first_names)

    third = _save(notes, 3)
    _commit(notes)
    second = _deliver(capsys)
    body = second.split("\n", 1)[1].rsplit("\n", 1)[0]
    assert_output_policy("wi_queue_repeat", body)
    assert third in body


def test_full_guidance_is_kept_until_the_notice_is_delivered(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notes = _direct_notes(tmp_path, monkeypatch, _SESSION)
    _save(notes, 9)
    _record_start(notes)
    _save(notes, 1)
    _commit(notes)
    undelivered = process_wi_notifications.build_notice(_SESSION)
    assert undelivered is not None and undelivered.full_guidance
    retried = process_wi_notifications.build_notice(_SESSION)
    assert retried is not None and retried.full_guidance and "process-wi/SKILL.md" in retried.text.body


def test_late_delivery_keeps_the_newer_scan_cursor(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notes = _direct_notes(tmp_path, monkeypatch, _SESSION)
    _save(notes, 1)
    _record_start(notes)
    assert process_wi_notifications.build_notice(_SESSION) is None
    first = _save(notes, 2)
    _commit(notes)
    old = process_wi_notifications.build_notice(_SESSION)
    assert old is not None and first in old.text.body
    second = _save(notes, 3)
    _commit(notes)
    new = process_wi_notifications.build_notice(_SESSION)
    assert new is not None and first in new.text.body and second in new.text.body
    process_wi_notifications.finish_notice(_SESSION, new.receipt)
    new_state = session_state.read_state(_SESSION)["process_wi_change_notifications"]
    process_wi_notifications.finish_notice(_SESSION, old.receipt)
    assert session_state.read_state(_SESSION)["process_wi_change_notifications"] == new_state

    def unexpected_scan(*_args: object, **_kwargs: object) -> None:
        pytest.fail("遅着で最新の索引の照合結果が失われた")

    monkeypatch.setattr(process_wi_notifications.queue_changes, "scan", unexpected_scan)
    assert process_wi_notifications.build_notice(_SESSION) is None


def _save_thread(notes: pathlib.Path, number: int, thread: object) -> str:
    from agent_toolkit._atk.wi import uwi_thread

    assert isinstance(thread, uwi_thread.Thread)
    name = f"20261101-000000-{number:03d}.md"
    path = notes / "2026" / "11" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\ntype: uwi\nstate: inbox\ntarget_repo: {_REPO}\n---\n" + thread.render(), encoding="utf-8")
    return name


def test_thread_answered_before_start_is_not_new_but_later_posts_are(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from agent_toolkit._atk.wi import uwi_thread

    notes = _direct_notes(tmp_path, monkeypatch, _SESSION)
    question = uwi_thread.QuestionInput("どちらにしますか？", (uwi_thread.Choice("A"), uwi_thread.Choice("B")), None, None)
    thread = uwi_thread.new_question_thread(question)
    thread = thread.with_posts([*thread.posts, uwi_thread.user_post("A")])
    name = _save_thread(notes, 7, thread)
    _record_start(notes)
    assert process_wi_notifications.build_notice(_SESSION) is None, "開始前に回答済みの投稿は新着にしない"
    reask = uwi_thread.question_post(question)
    thread = thread.with_posts([*thread.posts, reask, uwi_thread.user_post("B")])
    _save_thread(notes, 7, thread)
    _commit(notes)
    payload = json.dumps({"session_id": _SESSION, "tool_name": "Read", "tool_input": {}, "tool_response": "本文"})
    assert posttooluse.main(payload) == 0
    notice = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    assert name in notice and "新たに回答されたUWI" in notice
    assert process_wi_notifications.build_notice(_SESSION) is None, "同じ投稿は1回だけ届ける"


def test_build_notice_detects_same_second_same_size_commit(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from agent_toolkit._atk.wi import uwi_thread

    notes = _direct_notes(tmp_path, monkeypatch, _SESSION)
    index = notes / ".git" / "index"
    real_stat = pathlib.Path.stat

    def coarse_stat(self: pathlib.Path, *, follow_symlinks: bool = True) -> object:
        st = real_stat(self, follow_symlinks=follow_symlinks)
        if self == index:
            return SimpleNamespace(
                st_ino=100,
                st_size=st.st_size,
                st_mtime_ns=1700000000 * 10**9,
                st_ctime_ns=1700000000 * 10**9,
            )
        return st

    monkeypatch.setattr(pathlib.Path, "stat", coarse_stat)
    question = uwi_thread.QuestionInput("どちらにしますか？", (uwi_thread.Choice("A"), uwi_thread.Choice("B")), None, None)
    thread = uwi_thread.new_question_thread(question)
    thread = thread.with_posts([*thread.posts, uwi_thread.user_post("A")])
    name = _save_thread(notes, 8, thread)
    _record_start(notes)
    assert process_wi_notifications.build_notice(_SESSION) is None
    thread = thread.with_posts([*thread.posts, uwi_thread.question_post(question), uwi_thread.user_post("B")])
    _save_thread(notes, 8, thread)
    _commit(notes)
    notice = process_wi_notifications.build_notice(_SESSION)
    assert notice is not None and name in str(notice.text) and "新たに回答されたUWI" in str(notice.text)
