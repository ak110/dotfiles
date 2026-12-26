import datetime
import json
import subprocess

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import background_sync, entries, frontmatter, lease, snapshot, uwi, uwi_thread
from agent_toolkit._atk.wi.layout import entry_path
from agent_toolkit._atk.wi.mutations import transitions
from agent_toolkit._common import state_paths
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.atk_support import _make_subprocess_fake, _setup_notes, _write_awi_file
from agent_toolkit._testing.wi_bodies import question_json

_REPO = "github.com/example/foo"
_SINCE = "--closed-since=2026-12-14T00:00:00+09:00"
_UNTIL = "--closed-until=2026-12-15T00:00:00+09:00"


def _case(notes, index, state, *, stamp=None, metadata=None, kind="awi", extra=""):
    name = f"20261214-000000-{index:03d}.md"
    path = entry_path(notes, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    extra_key = f"adopted_at: '{metadata}'\n" if metadata is not None else ""
    path.write_text(
        f"---\ntype: {kind}\nstate: {state}\ntarget_repo: {_REPO}\n{extra_key}---\n\n# 見本{index}\n", encoding="utf-8"
    )
    if stamp is not None:
        entries.stamp_result(path, outcome=state, now=datetime.datetime.fromisoformat(stamp))
    if extra:
        with path.open("a", encoding="utf-8") as file:
            file.write(extra)
    return path


def _list(home, capsys, *args, expected_code=0):
    target = [] if "--configured-repos" in args else [f"--target-repo={_REPO}"]
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "list", *target, *args], home=home)
    stdout, stderr = capsys.readouterr()
    assert result.value.code == expected_code, stderr
    return stdout, stderr


def _rows(text):
    return {json.loads(line)["filename"] for line in text.splitlines()}


@pytest.fixture
def closed_notes(tmp_path):
    notes = _setup_notes(tmp_path)
    _case(notes, 1, "adopted", stamp="2026-12-20T00:00:00Z", metadata="2026-12-13T15:00:00Z")
    _case(notes, 2, "adopted", stamp="2026-12-14T05:00:00+01:00", kind="uwi", extra="\n## 参考\n\n注記\n")
    _case(notes, 3, "rejected", stamp="2026-12-14T23:59:59+09:00", metadata="2026-12-29T00:00:00Z")
    _case(notes, 4, "adopted", stamp="2026-12-14T15:00:00Z")
    _case(notes, 5, "rejected", stamp="2026-12-13T14:59:59Z")
    _case(notes, 6, "inbox", extra="\n## 処理結果\n\n- 採否: adopted\n- 処理日時: 2026-12-14T12:00:00+09:00\n")
    _case(notes, 7, "adopted", stamp="2026-12-14T12:00:00+09:00", metadata="bad")
    _case(notes, 8, "rejected")
    _case(notes, 9, "rejected", extra="\n## 処理結果\n\n- 採否: rejected\n- 処理日時: 2026-12-14T12:00:00\n")
    _case(notes, 10, "rejected", extra="\n## 処理結果\n\n- 採否: adopted\n- 処理日時: 2026-12-14T12:00:00+09:00\n")
    _case(
        notes, 11, "rejected", extra="\n## 処理結果\n\n- 採否: rejected\n\n```md\n- 処理日時: 2026-12-14T12:00:00+09:00\n```\n"
    )
    _case(notes, 12, "rejected", stamp="2026-12-14T12:00:00+09:00", extra="- 処理日時: 2026-12-14T13:00:00+09:00\n")
    _case(notes, 13, "rejected", stamp="2026-12-14T12:00:00+09:00", extra="- 採否: rejected\n")
    _case(notes, 14, "adopted", stamp="2026-12-14T12:00:00+09:00", metadata="")
    _case(
        notes,
        15,
        "rejected",
        stamp="2026-12-14T12:00:00+09:00",
        extra="\n## 処理結果\n\n- 採否: rejected\n\n## 他の節\n\n- 処理日時: 2026-12-14T12:00:00+09:00\n",
    )
    return notes


def _names(*indexes):
    return {f"20261214-000000-{i:03d}.md" for i in indexes}


@pytest.mark.parametrize(
    ("range_args", "state_args", "result"),
    [
        ([_SINCE, _UNTIL], [], _names(1, 2, 3)),
        ([_SINCE, _UNTIL], ["--state=adopted"], _names(1, 2)),
        ([_SINCE, _UNTIL], ["--state=processing,rejected"], _names(3)),
        ([_SINCE], [], _names(1, 2, 3, 4)),
        ([_UNTIL], [], _names(1, 2, 3, 5)),
    ],
)
def test_closed_range_json_and_default_state(tmp_path, capsys, closed_notes, range_args, state_args, result):
    raw, _ = _list(tmp_path, capsys, "--jsonl", *range_args, *state_args)
    assert _rows(raw) == result


def test_summary_count_and_snapshot_use_existing_meanings(tmp_path, capsys, closed_notes, monkeypatch):
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    worktree = git_repository.init_repository(tmp_path / "repo", origin=f"https://{_REPO}.git")
    monkeypatch.setenv(
        "AGENT_TOOLKIT_CONFIG_REPOSITORIES", json.dumps({_REPO: {"edit": "allow", "path": str(worktree), "process_loop": True}})
    )
    captured = tmp_path / "before.json"
    raw, _ = _list(tmp_path, capsys, "--summary-only", _SINCE, _UNTIL, "--snapshot-output", str(captured))
    assert _rows(raw) == _names(1, 2, 3)
    assert (_REPO, "20261214-000000-006.md") in snapshot.read(captured)
    for output, expected in (("--summary-only", _names(1, 2)), ("--jsonl", _names(1, 2)), ("--count", "2")):
        result, _ = _list(tmp_path, capsys, "--configured-repos", "--state=adopted", output, _SINCE, _UNTIL)
        assert (result.strip() if isinstance(expected, str) else _rows(result)) == expected


@pytest.mark.parametrize(
    "args",
    [
        ["--closed-since=2026-12-14"],
        ["--closed-until=2026-12-14T12:00:00"],
        ["--closed-since=2026-12-14T00:00:00+09:00", "--closed-until=2026-12-13T15:00:00Z"],
        [_SINCE, "--closed-until=2026-12-13T14:59:59Z"],
        [_SINCE, "--selection-candidates", "--state=processable"],
        [_SINCE, "--staleness-for=20261214-000000-001.md"],
    ],
)
def test_invalid_closed_range_is_rejected_before_any_queue_read(tmp_path, capsys, monkeypatch, args):
    monkeypatch.setattr(background_sync, "prepare_read", lambda *_args, **_kwargs: pytest.fail("read started"))
    out, err = _list(tmp_path, capsys, *args, expected_code=2)
    assert out == ""
    assert "--closed-" in err


def test_default_closed_selection_does_not_mutate_synthetic_notes(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    notes = git_repository.init_repository(tmp_path / "private-notes", origin=str(tmp_path / "synthetic-origin.git"))
    selected = _case(notes, 1, "adopted", stamp="2026-12-14T12:00:00+09:00")
    active = _case(notes, 2, "inbox")
    head = git_repository.commit_all(notes, "synthetic history")
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    monkeypatch.setattr(state_paths, "state_dir", lambda: runtime)
    monkeypatch.setattr(background_sync, "schedule", lambda *_args: pytest.fail("implicit sync"))
    monkeypatch.setattr(lease, "reconcile", lambda *_args, **_kwargs: pytest.fail("reconcile"))
    monkeypatch.setattr(snapshot, "record_list_start", lambda *_args, **_kwargs: pytest.fail("implicit start record"))
    monkeypatch.setattr(entries.entry_index, "EntryIndex", lambda *_args, **_kwargs: pytest.fail("persistent index"))
    config = notes / ".git/config"
    before = [file.read_bytes() for file in (selected, active, config)]
    result, _ = _list(tmp_path, capsys, "--state=processable,adopted", "--count", _SINCE, _UNTIL)
    assert result.strip() == "1"
    assert git_repository.run_git(notes, "rev-parse", "HEAD").stdout.strip() == head
    assert not git_repository.run_git(notes, "status", "--porcelain").stdout.strip()
    assert before == [file.read_bytes() for file in (selected, active, config)]
    assert not list(runtime.iterdir())


def test_explicit_pull_is_forwarded_in_ranged_listing(tmp_path, capsys, closed_notes, monkeypatch):
    calls = []
    monkeypatch.setattr(background_sync, "prepare_read", lambda notes, *, skip, force: calls.append((notes, skip, force)))
    monkeypatch.setattr(lease, "reconcile", lambda *_args, **_kwargs: None)
    output, _ = _list(tmp_path, capsys, "--pull", "--count", _SINCE, _UNTIL)
    assert output.strip() == "3"
    assert calls == [(closed_notes, False, True)]


def test_reopened_uwi_is_listed_by_its_last_closing_time(tmp_path, capsys, monkeypatch):
    notes = _setup_notes(tmp_path)
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    question, _extra, _type = uwi_thread.question_input_from_json(question_json("どちらにしますか？", ("A", "B")))
    path = _case(notes, 1, "inbox", kind="uwi")
    metadata = {"type": "uwi", "state": "inbox", "target_repo": _REPO, "question_type": "choice"}
    path.write_text(
        frontmatter.serialize_frontmatter(metadata, uwi_thread.new_question_thread(question).render()), encoding="utf-8"
    )
    for answer, closed in (("A", "2026-12-13T12:00:00+09:00"), ("やはりB", "2026-12-14T12:00:00+09:00")):
        uwi.answer_uwi(notes, filename=path.name, answer=answer)
        assert entries.entry_state_of(path) == "inbox"
        last = uwi_thread.last_user_post(path.read_text(encoding="utf-8"))
        assert last is not None
        transitions.transition_entries(
            notes,
            action="adopt",
            filenames=[path.name],
            answer_dispositions=json.dumps({path.name: {"reason": "確かめた", "post": last.id}}),
            now=datetime.datetime.fromisoformat(closed),
        )
    assert path.read_text(encoding="utf-8").count("- 採否: adopted") == 2
    assert _rows(_list(tmp_path, capsys, "--summary-only", _SINCE, _UNTIL)[0]) == {path.name}
    assert not _rows(_list(tmp_path, capsys, "--summary-only", _UNTIL.replace("12-15", "12-14"))[0])


def test_day_window_reduces_synthetic_history_output(tmp_path, capsys):
    notes = _setup_notes(tmp_path)
    for count in range(36):
        day = count // 3 + 10
        _case(notes, count + 1, "adopted", stamp=f"2026-12-{day:02d}T12:00:00+09:00")
    complete, _ = _list(tmp_path, capsys, "--skip-pull", "--state=adopted", "--summary-only")
    day, _ = _list(tmp_path, capsys, "--state=adopted", "--summary-only", _SINCE, _UNTIL)
    assert len(_rows(complete)) == 36
    assert _rows(day) == _names(13, 14, 15)
    assert len(day.encode("utf-8")) < len(complete.encode("utf-8")) // 10


@pytest.mark.parametrize("invalid", ["2026-12-14!00:00:00+09:00", "2026-12-14T00:00:00+08:60", "20261214T000000+0900"])
@pytest.mark.parametrize("bound", ["--closed-since", "--closed-until"])
def test_invalid_date_syntax_is_rejected_by_cli(tmp_path, capsys, monkeypatch, invalid, bound):
    monkeypatch.setattr(background_sync, "prepare_read", lambda *_args, **_kwargs: pytest.fail("invalid query began reading"))
    output, error = _list(tmp_path, capsys, f"{bound}={invalid}", expected_code=2)
    assert not output and bound in error


@pytest.mark.parametrize(
    ("state", "metadata", "result_lines"),
    [
        ("adopted", "2026-12-14!12:00:00+09:00", "- 採否: adopted\n- 処理日時: 2026-12-14T12:00:00+09:00\n"),
        ("rejected", None, "- 採否: rejected\n- 処理日時: 2026-12-14!12:00:00+09:00\n"),
        ("rejected", None, "- 採否: rejected\n- 処理日時: 2026-12-14T12:00:00+09:00\n- 処理日時:\n"),
        ("rejected", None, "- 採否: rejected\n- 処理日時: 2026-12-14T12:00:00+09:00\n- 採否:\n"),
    ],
)
def test_invalid_date_syntax_or_empty_duplicate_is_not_a_closure(tmp_path, capsys, state, metadata, result_lines):
    notes = _setup_notes(tmp_path)
    _case(notes, 1, state, metadata=metadata, extra=f"\n## 処理結果\n\n{result_lines}")
    for flag, expected in (("--count", "0"), ("--summary-only", ""), ("--jsonl", "")):
        output, _ = _list(tmp_path, capsys, flag, _SINCE, _UNTIL)
        assert output.strip() == expected


@pytest.mark.parametrize("range_args", [[_SINCE, _UNTIL], [_SINCE], [_UNTIL], [_SINCE, _UNTIL, "--state=adopted"]])
def test_grep_selects_the_same_closed_entries_as_list(tmp_path, capsys, closed_notes, range_args):
    listed = _rows(_list(tmp_path, capsys, "--summary-only", *range_args)[0])
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "grep", "見本", f"--target-repo={_REPO}", "--summary-only", *range_args], home=tmp_path)
    stdout, stderr = capsys.readouterr()
    assert result.value.code == 0, stderr
    assert listed and _rows(stdout) == listed


def test_grep_rejects_an_empty_closed_range(tmp_path, capsys, closed_notes):
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "grep", "見本", _SINCE, _UNTIL.replace("12-15", "12-14")], home=tmp_path)
    assert result.value.code == 2
    assert "--closed-until" in capsys.readouterr().err


def test_list_created_since_uses_the_submission_date_in_the_name(tmp_path, capsys):
    notes = _setup_notes(tmp_path)
    for name in ("20261213-235959-001.md", "20261214-000000-001.md", "20261220-120000-001.md", "legacy.md"):
        _write_awi_file(notes, name, target_repo=_REPO, body="見本")
    stdout, _ = _list(tmp_path, capsys, "--skip-pull", "--summary-only", "--created-since=2026-12-14")
    assert _rows(stdout) == {"20261214-000000-001.md", "20261220-120000-001.md"}
    _, stderr = _list(tmp_path, capsys, "--created-since=2026-02-30", expected_code=2)
    assert "--created-since" in stderr
