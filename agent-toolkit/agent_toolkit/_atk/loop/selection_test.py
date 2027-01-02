import itertools
import json
import pathlib
import shlex
import sys
import time
import types
from collections.abc import Callable
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import output_file, place
from agent_toolkit._atk.loop import cli, lane_presence, runner, selection, snapshot, surplus
from agent_toolkit._atk.loop_state import publication_scope
from agent_toolkit._atk.wi import assignments, constants, entry_index, entry_store, lease, listing_candidates
from agent_toolkit._atk.wi.layout import entry_path
from agent_toolkit._common import file_lock, session_launchers, session_registry
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.wi_entry_files import HELD_LEASE, write_awi, write_uwi
from agent_toolkit.atk_test import _setup_notes, _write_awi_file

type Run = Callable[..., str]

_REAL_LANE_WIS = assignments.lane_wis


def _assignment_repo(tmp_path: pathlib.Path, notes: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    monkeypatch.setattr(assignments, "lane_wis", _REAL_LANE_WIS)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sup")
    monkeypatch.setenv("CLAUDECODE", "1")
    repo = tmp_path / "repo"
    (repo / "README.md").write_text("foo", encoding="utf-8")
    git_repository.commit_all(repo, "first")
    return repo


@pytest.fixture(name="notes")
def _notes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    repo = git_repository.init_repository(tmp_path / "repo", origin="https://github.com/example/foo.git")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", json.dumps({str(repo): {"edit": "allow", "process_loop": True}}))
    monkeypatch.setattr(assignments, "lane_wis", dict)
    return _setup_notes(tmp_path)


@pytest.fixture(name="run")
def _run(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Run:
    def run(*argv: str, session: str = "first", code: int = 0) -> str:
        runner.root().mkdir(parents=True, exist_ok=True)
        (runner.root() / "state.json").write_text(json.dumps({"orchestrator": session, "supervisor_id": "sup"}))
        monkeypatch.setattr(cli, "_own_session", lambda: session)
        with pytest.raises(SystemExit) as result:
            atk.main(["wi", "process-loop", *argv], home=tmp_path)
        assert result.value.code == code
        captured = capsys.readouterr()
        return captured.out if code == 0 else captured.err

    return run


def _name(number: int) -> str:
    return f"20261201-000000-{number:03d}.md"


def _settle(monkeypatch: pytest.MonkeyPatch) -> None:
    """書いた直後のWIも、更新の途中でないものとして索引へ保存させる。 pyfltr: allow-comment(判断の理由)"""
    clock = types.SimpleNamespace(time_ns=lambda: time.time_ns() + 10_000_000_000, monotonic=time.monotonic)
    monkeypatch.setattr(entry_index, "time", clock)


def _judge(run: Run, tmp_path: pathlib.Path, values: object, **kwargs) -> str:
    path = tmp_path / "selection-input.json"
    path.write_text(json.dumps(values, ensure_ascii=False), encoding="utf-8")
    return run("judgment", "selection", "--file", str(path), **kwargs)


def _line(table: str, name: str) -> str:
    return next(line for line in table.splitlines() if line.startswith(name))


def _listed(table: str) -> list[str]:
    return [line.split()[0] for line in table.splitlines() if line.startswith("2026")]


def _change(notes: pathlib.Path, name: str, old: str, new: str) -> None:
    path = entry_path(notes, name)
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new), encoding="utf-8")


def _next(table: str) -> list[str]:
    return shlex.split(next(line for line in table.splitlines() if line.startswith("atk lane create ")))[1:]


def _wis(argv: list[str]) -> list[str]:
    return [value for option, value in itertools.pairwise(argv) if option == "--wi"]


def test_successor_sees_judgments_and_only_body_changes(tmp_path: pathlib.Path, notes: pathlib.Path, run: Run) -> None:
    same, metadata_only, before_record, after_record, fresh = map(_name, range(1, 6))
    for name in (same, metadata_only, before_record, after_record):
        _write_awi_file(notes, name, body=f"# 表題{name}\n\n本文")
    assert run("candidates").count("〔新〕") == 1 + 1 + 4

    _change(notes, before_record, "本文", "読んだ後の追記")
    _judge(run, tmp_path, dict.fromkeys((same, metadata_only, before_record, after_record), "lane-02の取り込みの後"))
    _change(notes, after_record, "本文", "記録の後の追記")
    _change(notes, metadata_only, "type: awi\n", "type: awi\nsource: intervene\n")
    _write_awi_file(notes, fresh, body="# 新着\n\n本文")

    table = run("candidates", session="second")
    marks = {name: _line(table, name).split("〔")[1][0] for name in (same, metadata_only, before_record, after_record, fresh)}
    assert marks == {same: "済", metadata_only: "済", before_record: "変", after_record: "変", fresh: "新"}
    assert f"表題{same}" in _line(table, same) and _line(table, same).endswith("lane-02の取り込みの後")

    _judge(run, tmp_path, {same: ""}, session="second")
    assert "〔新〕" in _line(run("candidates", session="second"), same)


def test_undecided_wis_are_listed_before_the_next_assignment(
    notes: pathlib.Path, run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    waiting, interrupted, claimed, far = map(_name, range(1, 5))
    here = place.current()
    monkeypatch.setattr(lease, "_supervisor_state", lambda: ("sup", True))
    for name in (waiting, interrupted, claimed, far):
        _write_awi_file(notes, name)
        _change(notes, name, "github.com/example/foo", constants.UNDECIDED_REPO)
    for name, host, session in ((interrupted, here.host, "sup"), (claimed, here.host, "other"), (far, "elsewhere", "sup")):
        owner = (
            f"owner:\n  id: {name}\n  host: {host}\n  user: {here.user}\n  system: {here.system}\n"
            f"  kind: process_loop\n  session: {session}\n  acquired: '2026-12-20T00:00:00+00:00'\n"
        )
        _change(notes, name, "state: inbox\n", f"state: processing\n{owner}")
    _settle(monkeypatch)
    reads: list[pathlib.Path] = []
    read_text = pathlib.Path.read_text

    def read(path: pathlib.Path, *args: Any, **kwargs: Any) -> str:
        if path.name == waiting:
            reads.append(path)
        return read_text(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(pathlib.Path, "read_text", read)
        head, _, rest = run("candidates").partition("## 次の割り当て")
    assert len(reads) == 1
    assert "## 行き先を決めていないAWI 2件" in head
    assert waiting in head and interrupted in head, "途中で担当が止まった分も、後任に示す"
    assert claimed not in head + rest and far not in head + rest, "別の担当が決めている間は、もう一度決めさせない"
    queue = snapshot.scan_queue(notes, time.time(), snapshot.scan_entries(notes))
    assert queue is not None and queue["undecided"] == [waiting, interrupted]


def test_rows_tell_how_each_candidate_can_be_assigned(notes: pathlib.Path, run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    assigned, others, together, merge, own, behind, behind_next = map(_name, range(1, 8))
    for name in (assigned, others, together, merge, own, behind, behind_next):
        _write_awi_file(notes, name)
    _change(notes, others, "state: inbox\n", f"state: processing\n{HELD_LEASE}")
    _change(notes, own, "state: inbox\n", "state: processing\n")
    for name, prerequisite in ((together, merge), (behind, own), (behind_next, behind)):
        _change(notes, name, "type: awi\n", f"type: awi\ndepends_on: [{prerequisite}]\n")
    _change(notes, merge, "type: awi\n", "type: awi\nmerge_branch: feat/done\n")
    monkeypatch.setattr(assignments, "lane_wis", lambda: {"lane-01": frozenset({assigned})})

    table = run("candidates")

    assert (
        "github.com/example/foo: 未割当1件、再開1件、一括着手可1件、先行の処理待ち2件、"
        "レーンに割り当て済み1件、他のセッションが処理中1件\n" in table
    )
    assert "## 次の割り当て: なし（割り当てられるWIがない）\n" in table and "## 割り当ての列 0件" in table
    assert "## すぐ処置するもの 2件\n" in table and _listed(table) == [merge, own]
    assert f"先行の処理待ち: 3件（先行: {merge}、{own}）" in table, "先行が列の外にあれば、名前を並べず先行だけを示す"
    assert " マージ用 " in _line(table, merge)
    assert " 再開 " in _line(table, own)
    assert f"他のセッションが処理中: {others}\n" in table
    monkeypatch.setattr(publication_scope, "responsible", lambda repo: False)
    filtered = run("candidates", "--all")
    assert " マージ用 " not in filtered and " 再開 " in _line(filtered, own)
    assert (
        "未割当0件、再開1件、一括着手可1件、先行の処理待ち2件、レーンに割り当て済み1件、他のセッションが処理中1件、公開担当の取り込み待ち1件"
        in filtered
    )


def test_ended_delegates_under_the_supervisor_are_resumed(
    notes: pathlib.Path, run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    resolution = session_registry.Resolution
    states = {
        "ended": session_registry.SessionResolution(resolution.TERMINAL),
        "expired": session_registry.SessionResolution(resolution.RELEASED, released_reason="retention_expired"),
        "running": session_registry.SessionResolution(resolution.RUNNING),
        "child-of-running": session_registry.SessionResolution(resolution.TERMINAL),
        "far": session_registry.SessionResolution(resolution.TERMINAL),
    }
    launchers = dict.fromkeys(states, "sup") | {"child-of-running": "running"}
    missing = session_registry.SessionResolution(resolution.MISSING)
    monkeypatch.setattr(session_registry, "resolve", lambda session, **_options: states.get(session, missing))
    monkeypatch.setattr(session_launchers, "read_launcher", lambda path: launchers.get(pathlib.Path(path).stem))
    monkeypatch.setattr(lease, "_supervisor_state", lambda: ("sup", True))
    here = place.current()
    names = {session: _name(number) for number, session in enumerate(states, 1)}
    for session, name in names.items():
        _write_awi_file(notes, name)
        owner = (
            f"owner:\n  id: id-{session}\n  host: {'elsewhere' if session == 'far' else here.host}\n  user: {here.user}\n"
            f"  system: {here.system}\n  kind: delegate\n  session: {session}\n  acquired: '2026-12-20T00:00:00+00:00'\n"
        )
        _change(notes, name, "state: inbox\n", f"state: processing\n{owner}")

    table = run("candidates")

    assert "再開2件、他のセッションが処理中3件" in table
    assert _listed(table) == [names["ended"], names["expired"]]
    assert all(" 再開 " in _line(table, names[session]) for session in ("ended", "expired"))

    monkeypatch.setattr(lease, "_supervisor_state", lambda: ("sup", False))
    assert "他のセッションが処理中5件" in run("candidates")


def test_newer_settled_rows_are_grouped_by_judgment(tmp_path: pathlib.Path, notes: pathlib.Path, run: Run) -> None:
    names = [_name(number) for number in range(1, selection.OLDEST_LIMIT + 5)]
    for name in names:
        _write_awi_file(notes, name)
    _change(notes, names[-1], "type: awi\n", f"type: awi\ndepends_on: [{names[-2]}]\n")
    run("candidates")
    _judge(run, tmp_path, {**dict.fromkeys(names, "順番待ち"), names[-2]: "lane-02の取り込みの後"})

    table = run("candidates", session="second")
    assert _listed(table) == names[: selection.OLDEST_LIMIT]
    assert "残りの〔済〕4件" in table
    assert f"- 順番待ち: {names[-4]}、{names[-3]}\n" in table
    assert f"- lane-02の取り込みの後: {names[-2]}\n" in table
    assert f"- 一括着手可（{names[-2]}） 順番待ち: {names[-1]}\n" in f"{table}\n"
    assert _listed(run("candidates", "--all", session="second")) == names


def test_later_tables_in_a_conversation_show_changes_and_the_oldest(
    tmp_path: pathlib.Path, notes: pathlib.Path, run: Run
) -> None:
    names = [_name(number) for number in range(1, selection.OLDEST_LIMIT + 6)]
    *_, unchanged, body, waiting, unjudged = names
    for name in names:
        _write_awi_file(notes, name, body="# 表題\n\n本文")
    run("candidates")
    _judge(run, tmp_path, dict.fromkeys(names[:-1], "順番待ち"))
    _change(notes, body, "本文", "追記")
    _change(notes, waiting, "type: awi\n", f"type: awi\ndepends_on: [{body}]\n")

    table = run("candidates")
    assert _listed(table) == [*names[: selection.OLDEST_LIMIT], body, waiting, unjudged]
    assert f"割り当ての列 {len(names)}件" in table
    assert "変わらない候補: 2件" in table and unchanged not in _listed(table)

    _judge(run, tmp_path, {waiting: "先行と同じレーンへ"})
    assert _listed(run("candidates")) == [*names[: selection.OLDEST_LIMIT], body, unjudged]


def test_judgment_is_reviewed_when_the_prerequisite_starts_or_ends(
    tmp_path: pathlib.Path, notes: pathlib.Path, run: Run
) -> None:
    first, second, waiting = map(_name, range(1, 4))
    for name in (first, second, waiting):
        _write_awi_file(notes, name)
    _change(notes, waiting, "type: awi\n", f"type: awi\ndepends_on: [{first}, {second}]\n")
    run("candidates")
    _judge(run, tmp_path, {waiting: "順番待ち"})

    _change(notes, first, "state: inbox\n", "state: adopted\n")
    assert "〔済〕" in _line(run("candidates", "--all"), waiting)
    _change(notes, second, "state: inbox\n", "state: processing\n")
    table = run("candidates", "--all")
    assert f"先行の処理待ち: 1件（先行: {second}）" in table and waiting not in _listed(table)

    _judge(run, tmp_path, {waiting: "lane-02の取り込みの後"})
    _change(notes, second, "state: processing\n", "state: adopted\n")
    assert "〔変〕" in _line(run("candidates", "--all"), waiting)


def test_full_table_of_a_hundred_judged_candidates_is_printed(tmp_path: pathlib.Path, notes: pathlib.Path, run: Run) -> None:
    names = [_name(number) for number in range(1, 101)]
    for name in names:
        _write_awi_file(notes, name, body="# " + "題" * 60 + "\n\n本文")
    run("candidates")
    _judge(run, tmp_path, dict.fromkeys(names, "判" * selection.TEXT_LIMIT))
    assert len(run("candidates", "--all").encode()) < output_file.AUTO_SAVE_THRESHOLD_BYTES


def test_long_or_wrapped_judgment_is_kept_in_full_and_shortened_in_table(
    tmp_path: pathlib.Path, notes: pathlib.Path, run: Run
) -> None:
    _write_awi_file(notes, _name(1))
    run("candidates")
    text = "理由\n" + "長" * selection.TEXT_LIMIT
    _judge(run, tmp_path, {_name(1): text})
    line = _line(run("candidates", "--all"), _name(1))
    assert "理由 長" in line and line.endswith("…")
    assert text.replace("\n", " ") in (runner.root() / "selection.json").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("bad", "reason"),
    [
        ({_name(9): "候補でないWI"}, "候補の表にない"),
        ({_name(3): "割り当て済みのWI"}, "候補の表にない"),
        ([], "JSONオブジェクト"),
    ],
)
def test_invalid_input_records_nothing(
    tmp_path: pathlib.Path, notes: pathlib.Path, run: Run, monkeypatch: pytest.MonkeyPatch, bad: object, reason: str
) -> None:
    for number in (1, 2, 3):
        _write_awi_file(notes, _name(number))
    monkeypatch.setattr(assignments, "lane_wis", lambda: {"lane-01": frozenset({_name(3)})})
    run("candidates")
    values = {_name(2): "順番待ち", **bad} if isinstance(bad, dict) else bad
    error = _judge(run, tmp_path, values, code=2)
    assert reason in error and "--file" in error.splitlines()[-1]
    assert "〔新〕2件" in run("candidates")


def test_only_the_current_orchestrator_changes_the_record(
    tmp_path: pathlib.Path, notes: pathlib.Path, run: Run, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_awi_file(notes, _name(1))
    run("candidates")
    _judge(run, tmp_path, {_name(1): "順番待ち"})
    before = (runner.root() / selection.NAME).read_bytes()
    _change(notes, _name(1), "state: inbox\n", "state: hold\n")

    monkeypatch.setattr(cli, "_own_session", lambda: "someone-else")
    for argv in (["candidates"], ["judgment", "selection", "--file", str(tmp_path / "selection-input.json")]):
        with pytest.raises(SystemExit):
            atk.main(["wi", "process-loop", *argv], home=tmp_path)
    assert "現在のオーケストレーター" in capsys.readouterr().err
    assert (runner.root() / selection.NAME).read_bytes() == before


def test_judgment_is_dropped_when_the_wi_leaves_the_candidates(tmp_path: pathlib.Path, notes: pathlib.Path, run: Run) -> None:
    _write_awi_file(notes, _name(1))
    run("candidates")
    _judge(run, tmp_path, {_name(1): "順番待ち"})
    _change(notes, _name(1), "state: inbox\n", "state: hold\n")
    run("candidates")
    _change(notes, _name(1), "state: hold\n", "state: inbox\n")
    assert "〔新〕" in _line(run("candidates"), _name(1))


def test_broken_selection_record_is_rebuilt(tmp_path: pathlib.Path, notes: pathlib.Path, run: Run) -> None:
    _write_awi_file(notes, _name(1))
    run("candidates")
    (runner.root() / selection.NAME).write_text("{", encoding="utf-8")
    assert "〔新〕" in _line(run("candidates"), _name(1))
    _judge(run, tmp_path, {_name(1): "順番待ち"})
    assert "〔済〕" in _line(run("candidates"), _name(1))


def test_marked_awi_is_listed_after_the_rest_and_counted_as_unassigned(
    tmp_path: pathlib.Path, notes: pathlib.Path, run: Run, capsys: pytest.CaptureFixture[str]
) -> None:
    minor, normal = map(_name, range(1, 3))
    _write_awi_file(notes, minor, body="# 軽い不具合\n\n本文")
    _write_awi_file(notes, normal)
    assert _listed(run("candidates")) == [minor, normal]
    _judge(run, tmp_path, {minor: "後で再点検する"})
    _change(notes, minor, "type: awi\n", "type: awi\npriority: low\n")

    table = run("candidates")
    assert _listed(table) == [normal, minor]
    assert "未割当2件\n" in table
    assert " low 軽い不具合 〔済〕" in _line(table, minor)
    assert "low" not in _line(table, normal)

    list_args = ["wi", "list", "--state=processable", "--skip-pull", "--target-repo", str(tmp_path / "repo"), "--jsonl"]
    with pytest.raises(SystemExit) as result:
        atk.main([*list_args, "--selection-candidates"], home=tmp_path)
    assert result.value.code == 0
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [(row["filename"], row["ready"], row.get("priority")) for row in rows] == [
        (normal, True, None),
        (minor, True, "low"),
    ]


def test_high_awi_is_listed_first_and_reported_to_the_queue(notes: pathlib.Path, run: Run) -> None:
    older, urgent, cooling = map(_name, range(1, 4))
    for name in (older, urgent, cooling):
        _write_awi_file(notes, name)
    _change(notes, urgent, "type: awi\n", "type: awi\npriority: high\n")
    _change(notes, cooling, "type: awi\n", "type: awi\npriority: high\ncooldown_until: '2999-01-01T00:00:00+09:00'\n")

    table = run("candidates")
    assert _listed(table) == [urgent, older]
    assert " high " in _line(table, urgent)
    queue = snapshot.scan_queue(notes, time.time(), snapshot.scan_entries(notes))
    assert queue is not None and queue["high"] == {urgent: listing_candidates.UNASSIGNED}


def test_check_after_release_is_shown_apart_from_lane_work(notes: pathlib.Path, run: Run) -> None:
    for number in range(1, 13):
        _write_awi_file(notes, _name(number))
    check = _name(12)
    for number in (11, 12):
        _change(notes, _name(number), "type: awi\n", "type: awi\nobserves: 20260101-000000-001.md\n")

    waiting = _name(13)
    _write_awi_file(notes, waiting)
    _change(notes, waiting, "type: awi\n", f"type: awi\nobserves: {_name(1)}\ndepends_on: [{_name(1)}]\n")

    table = run("candidates")
    assert " 公開後の確認 " in _line(table, check)
    assert "## すぐ処置するもの 2件\n" in table and "## 割り当ての列 10件" in table
    assert _wis(_next(table)) == [_name(number) for number in range(1, 11)]
    assert f"先行の処理待ち: 1件（先行: {_name(1)}）" in table
    assert cli.listing_candidates.configured_repo_snapshot(notes)[0].lane_limit == 1
    entries = snapshot.scan_entries(notes)
    queue = snapshot.scan_queue(notes, time.time(), entries)
    assert queue is not None and queue["unassigned"] is not None
    assert (queue["unassigned"]["公開後の確認"]["count"], queue["unassigned"]["通常"]["count"]) == (2, 10)
    stopped = {"lane": "lane-01", "remaining_wis": [check]}
    assert lane_presence.from_queue(entries, {check}, rows=[stopped]) == lane_presence.from_queue([], set(), rows=[stopped])


def test_marked_awi_counts_toward_the_lane_limit(notes: pathlib.Path) -> None:
    for number in range(1, 12):
        _write_awi_file(notes, _name(number))
    _change(notes, _name(1), "type: awi\n", "type: awi\npriority: low\n")
    assert cli.listing_candidates.configured_repo_snapshot(notes)[0].lane_limit == 2


def test_judgment_and_table_saved_during_each_other_both_remain(
    tmp_path: pathlib.Path, notes: pathlib.Path, run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second, added = map(_name, range(1, 4))
    for name in (first, second):
        _write_awi_file(notes, name)
    run("candidates")
    arrange, mark = selection._arrange, selection.selection_low.mark

    def judged_meanwhile(*args, **kwargs):
        selection.judge(runner.root(), "first", {first: "lane-01へ入れる", second: "別の場所に任せる"})
        return arrange(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(selection, "_arrange", judged_meanwhile)
        run("candidates")
    record = selection.read(runner.root())
    assert {name: row.text for name, row in record.judged.items()} == {first: "lane-01へ入れる", second: "別の場所に任せる"}
    assert record.entrusted[second] > 0

    def listed_meanwhile(*args, **kwargs):
        _write_awi_file(notes, added)
        run("candidates")
        return mark(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(selection.selection_low, "mark", listed_meanwhile)
        selection.judge(runner.root(), "first", {first: "low。回避できる"}, private_notes=notes)
    record = selection.read(runner.root())
    assert added in record.shown and added in record.seen
    assert (record.judged[first].text, record.judged[second].text) == ("low。回避できる", "別の場所に任せる")


def test_every_save_of_the_selection_holds_its_lock(
    tmp_path: pathlib.Path, notes: pathlib.Path, run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = _name(1)
    _write_awi_file(notes, name)
    write = selection._write
    saved = []

    def locked(directory: pathlib.Path, record: selection.Record) -> None:
        with (directory / "selection.lock").open("a+b") as handle, pytest.raises((BlockingIOError, PermissionError)):
            file_lock.acquire_lock(handle, blocking=False)
        saved.append(record)
        write(directory, record)

    monkeypatch.setattr(selection, "_write", locked)
    run("candidates")
    _judge(run, tmp_path, {name: "lane-01へ入れる"})
    selection._complete_mark(runner.root(), {name}, {name: {"text": "low", "at": 0.0, "digest": ""}}, frozenset())
    assert len(saved) == 3


def _shares(monkeypatch: pytest.MonkeyPatch, *engines: str) -> None:
    found = [surplus.Surplus(engine, 50, 2_000_000_000.0, 0) for engine in engines]
    monkeypatch.setattr(surplus, "find", lambda *_args, **_kwargs: found)


def _improvement(notes: pathlib.Path, number: int) -> str:
    _write_awi_file(notes, name := _name(number))
    _change(notes, name, "type: awi\n", "type: awi\nsource: surplus-improvement\n")
    return name


@pytest.mark.parametrize("engines", [(), ("agy",)])
def test_surplus_work_is_only_counted_while_no_share_can_run_it(
    notes: pathlib.Path, run: Run, monkeypatch: pytest.MonkeyPatch, engines: tuple[str, ...]
) -> None:
    names = [_improvement(notes, number) for number in (1, 2)]
    _shares(monkeypatch, *engines)
    table = run("candidates")
    assert "通常のレーンへ入れない） 2件" in table and "一覧を省いた（--allで全件を出す）" in table
    assert not any(name in table for name in names)
    everything = run("candidates", "--all")
    assert all(name in everything for name in names)


def test_high_priority_surplus_improvement_is_assigned_ordinarily(
    notes: pathlib.Path, run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    urgent = _improvement(notes, 1)
    _change(notes, urgent, "source: surplus-improvement\n", "source: surplus-improvement\npriority: high\n")
    low = _improvement(notes, 2)
    _change(notes, low, "source: surplus-improvement\n", "source: surplus-improvement\npriority: low\n")
    normal = _improvement(notes, 3)
    _shares(monkeypatch)
    table = run("candidates")
    assert "## 次の割り当て:" in table and f"{urgent} " in table
    assert "通常のレーンへ入れない） 2件" in table
    assert low not in table and normal not in table

    [snapshot] = cli.listing_candidates.configured_repo_snapshot(notes)
    assert urgent not in snapshot.surplus_wis
    assert {low, normal} <= snapshot.surplus_wis
    assert snapshot.lane_limit == 1
    assert snapshot.surplus_lane_limit() == 1
    for number in range(4, 14):
        _write_awi_file(notes, _name(number))
    [larger] = cli.listing_candidates.configured_repo_snapshot(notes)
    assert larger.lane_limit == 2, "highの改善WIは通常のレーン上限に数える"
    assert larger.surplus_lane_limit() == 1, "highの改善WIは余り枠のレーン上限に数えない"


@pytest.mark.parametrize("engine", ["claude", "codex"])
def test_later_tables_show_only_the_changed_surplus_work(
    notes: pathlib.Path, run: Run, monkeypatch: pytest.MonkeyPatch, engine: str
) -> None:
    kept, changed = _improvement(notes, 1), _improvement(notes, 2)
    _shares(monkeypatch)
    run("candidates")
    _shares(monkeypatch, engine)
    first = run("candidates")
    assert kept in first and changed in first, "件数だけを出した表は、一覧を出したことにしない"
    _change(notes, changed, "source: surplus", "priority: low\nsource: surplus")
    added = _improvement(notes, 3)
    later = run("candidates")
    assert kept not in later and changed in later and added in later
    assert "変わらない候補: 1件" in later and selection.LEGEND not in later
    everything = run("candidates", "--all")
    assert kept in everything and selection.LEGEND in everything
    fresh = run("candidates", session="second")
    assert kept in fresh and selection.LEGEND in fresh


def test_repositories_without_work_are_gathered_into_one_line(
    tmp_path: pathlib.Path, notes: pathlib.Path, run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    repos = {str(tmp_path / "repo"): {"edit": "allow", "process_loop": True}}
    for name in ("quiet", "calm"):
        repo = git_repository.init_repository(tmp_path / name, origin=f"https://github.com/example/{name}.git")
        repos[str(repo)] = {"edit": "allow", "process_loop": True}
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", json.dumps(repos))
    _write_awi_file(notes, _name(1))
    for text in (run("candidates"), run("snapshot"), run("status", "--local")):
        assert "github.com/example/foo: 未割当1件" in text
        assert "ほか2リポジトリは未割当0件・稼働なし" in text
        assert "example/quiet" not in text and "example/calm" not in text


@pytest.mark.parametrize(
    "command",
    [
        ("list", "--count"),
        ("list", "--count", "--closed-since", "2026-01-01T00:00:00+09:00", "--state", "adopted"),
        ("process-loop", "candidates"),
        ("process-loop", "snapshot"),
        ("process-loop", "status"),
        ("process-loop", "status", "--json"),
    ],
)
@pytest.mark.parametrize(
    "alias",
    [
        "absolute",
        "relative",
        pytest.param("link", marks=pytest.mark.skipif(sys.platform == "win32", reason="リンクの作成に特権が要る")),
    ],
)
def test_queue_queries_reuse_unchanged_bodies(
    tmp_path: pathlib.Path, notes: pathlib.Path, monkeypatch: pytest.MonkeyPatch, command: tuple[str, ...], alias: str
) -> None:
    name = _name(1)
    _write_awi_file(notes, name)
    path = entry_path(notes, name)
    root = notes
    if alias == "relative":
        monkeypatch.chdir(notes.parent)
        root = pathlib.Path(notes.name)
    elif alias == "link":
        root = tmp_path / "alias"
        root.symlink_to(notes, target_is_directory=True)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(root))
    _settle(monkeypatch)
    monkeypatch.setattr(snapshot.wi_private_notes, "default_private_notes", lambda *_args: root)
    monkeypatch.setattr(cli, "_own_session", lambda: "first")
    monkeypatch.setattr(cli.place_status, "remote_states", list)
    monkeypatch.setattr(cli.service, "status_line", lambda: None)
    entry_index.EntryIndex.scan_cli(notes)
    reads = []
    for method in ("read_text", "read_bytes"):
        original = getattr(pathlib.Path, method)

        def read(self, *args, original=original, **kwargs):
            if self.name == path.name and self.resolve() == path.resolve():
                reads.append(self)
            return original(self, *args, **kwargs)

        monkeypatch.setattr(pathlib.Path, method, read)
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", *command], home=tmp_path)
    assert result.value.code == 0
    assert not reads


@pytest.mark.parametrize(
    ("command", "shown", "needed"),
    [
        (("list", "--state=inbox", "--jsonl", "--target-repo=github.com/example/foo"), (_name(1), '"ready":true'), [_name(3)]),
        (
            ("list", "--state=processable", "--jsonl", "--skip-pull", "--target-repo=github.com/example/foo"),
            (_name(1), '"ready":true'),
            [_name(3)],
        ),
        (("process-loop", "candidates"), (_name(1), "github.com/example/foo: 未割当1件"), [_name(3)]),
        (("process-loop", "candidates"), (), []),
        (("grep", "--state=open", "--target-repo=all", "--files-with-matches", "."), (_name(1),), []),
    ],
    ids=["list", "list-skip-pull", "candidates", "candidates-unregistered", "grep"],
)
def test_open_queries_scan_once_and_read_only_needed_closed_bodies(
    tmp_path: pathlib.Path,
    notes: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: tuple[str, ...],
    shown: tuple[str, ...],
    needed: list[str],
) -> None:
    repo = "github.com/example/foo"
    write_awi(notes, _name(1), target_repo=repo, depends_on=(_name(3),))
    for number, state in ((2, "adopted"), (4, "rejected")):
        write_awi(notes, _name(number), target_repo=repo, state=state)
    write_uwi(notes, _name(3), target_repo=repo, state="adopted", answer="はい")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    if not shown:
        monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", "{}")
    _settle(monkeypatch)
    monkeypatch.setattr(snapshot.wi_private_notes, "default_private_notes", lambda *_args: notes)
    monkeypatch.setattr(cli, "_own_session", lambda: "first")
    entry_index.EntryIndex.scan_cli(notes)
    loaded: list[str] = []
    scans: list[pathlib.Path] = []
    reads: list[str] = []
    load, walk, read_text = entry_store.EntryStore.load, entry_index.iter_entry_paths, pathlib.Path.read_text

    def recording_load(self: entry_store.EntryStore, **kwargs: Any) -> Any:
        result = load(self, **kwargs)
        loaded.extend(pathlib.Path(path).name for path in result[1])
        return result

    def recording_walk(root: pathlib.Path, **kwargs: Any) -> Any:
        scans.append(root)
        return walk(root, **kwargs)

    def recording_read(self: pathlib.Path, *args: Any, **kwargs: Any) -> str:
        if self.is_relative_to(notes) and self.suffix == ".md":
            reads.append(self.name)
        return read_text(self, *args, **kwargs)

    monkeypatch.setattr(entry_store.EntryStore, "load", recording_load)
    monkeypatch.setattr(entry_index, "iter_entry_paths", recording_walk)
    monkeypatch.setattr(pathlib.Path, "read_text", recording_read)
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", *command], home=tmp_path)
    assert result.value.code == 0
    captured = capsys.readouterr()
    assert all(text in captured.out for text in shown)
    assert ("対象として登録したリポジトリがない" in captured.err) == (not shown)
    assert loaded == [_name(1)]
    assert len(scans) == 1
    assert reads == needed
