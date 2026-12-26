import itertools
import json
import pathlib
import shlex
import time
from collections.abc import Callable

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import lane_records, output_file, place
from agent_toolkit._atk.loop import cli, lane_presence, periodic, runner, selection, snapshot, surplus
from agent_toolkit._atk.loop_state import drain, publication_scope
from agent_toolkit._atk.wi import assignments, constants, lease, listing_candidates
from agent_toolkit._atk.wi.layout import entry_path
from agent_toolkit._common import session_launchers, session_registry
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.wi_entry_files import HELD_LEASE
from agent_toolkit.atk_test import _setup_notes, _write_awi_file

type Run = Callable[..., str]
_REAL_LANE_WIS = assignments.lane_wis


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
    head, _, rest = run("candidates").partition("## 次の割り当て")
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


def test_selection_judgment_marks_only_agent_bug_and_records_reason_for_rest(
    tmp_path: pathlib.Path, notes: pathlib.Path, run: Run
) -> None:
    git_repository.init_repository(notes)
    eligible, human, feature, quoted, normal = map(_name, range(1, 6))
    for name in (eligible, human, feature, quoted, normal):
        body = "# 軽い不具合"
        if name == quoted:
            body += "\n\n## ユーザー発言の逐語引用\n\n> ユーザーが頼んだ"
        _write_awi_file(notes, name, body=body)
        if name != human:
            kind = "feature" if name == feature else "bug"
            _change(notes, name, "type: awi\n", f"type: awi\nsource: agent\nkind: {kind}\n")
    git_repository.commit_all(notes, "before judgment")
    _listed(run("candidates"))
    judgment_text = "low。回避できる"
    _judge(run, tmp_path, dict.fromkeys([eligible, human, feature, quoted], judgment_text))
    for name in (eligible, human, feature, quoted):
        saved = entry_path(notes, name).read_text(encoding="utf-8")
        assert ("priority: low" in saved) is (name == eligible)
        assert selection.read(runner.root()).judged[name].text == judgment_text
    assert git_repository.git_output(notes, "show", "--pretty=format:", "--name-only", "HEAD") == (
        entry_path(notes, eligible).relative_to(notes).as_posix()
    )
    later = run("candidates", "--all")
    assert _listed(later)[-1] == eligible
    assert " low 軽い不具合 〔済〕" in _line(later, eligible)


def test_selection_rechecks_provenance_before_marking(tmp_path: pathlib.Path, notes: pathlib.Path, run: Run) -> None:
    git_repository.init_repository(notes)
    name = _name(1)
    _write_awi_file(notes, name)
    _change(notes, name, "type: awi\n", "type: awi\nsource: agent\n")
    git_repository.commit_all(notes, "agent source")
    run("candidates")
    _change(notes, name, "source: agent", "source: human")
    git_repository.commit_all(notes, "current human source")
    _judge(run, tmp_path, {name: "low。回避できる"})
    assert "priority" not in entry_path(notes, name).read_text(encoding="utf-8")
    assert selection.read(runner.root()).judged[name].text == "low。回避できる"


def test_rejected_mark_preserves_both_previous_note_and_judgment(
    tmp_path: pathlib.Path, notes: pathlib.Path, run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    git_repository.init_repository(notes)
    name = _name(1)
    _write_awi_file(notes, name)
    _change(notes, name, "type: awi\n", "type: awi\nsource: agent\n")
    ref = git_repository.commit_all(notes, "before judgment")
    run("candidates")
    _judge(run, tmp_path, {name: "前の判断"})
    original = entry_path(notes, name).read_bytes()

    def refused(*args: object, **kwargs: object) -> None:
        raise OSError("試験の保存拒否")

    monkeypatch.setattr(selection.selection_low.sync, "commit_guarded", refused)
    with pytest.raises(OSError, match="試験の保存拒否"):
        selection.judge(runner.root(), "first", {name: "low"}, private_notes=notes)
    assert selection.read(runner.root()).judged[name].text == "前の判断"
    assert entry_path(notes, name).read_bytes() == original
    assert git_repository.git_output(notes, "rev-parse", "HEAD") == ref
    assert git_repository.git_output(notes, "status", "--short") == ""


def test_selection_flag_pushes_only_the_guarded_mark_on_a_real_temp_remote(
    tmp_path: pathlib.Path, notes: pathlib.Path, run: Run
) -> None:
    origin = git_repository.init_bare_repository(tmp_path / "notes-remote")
    git_repository.init_repository(notes, initial_branch="main", origin=str(origin))
    name = _name(1)
    _write_awi_file(notes, name)
    _change(notes, name, "type: awi\n", "type: awi\nsource: agent\n")
    ref = git_repository.commit_all(notes, "before judgment")
    git_repository.run_git(notes, "push", "-u", "origin", "main")
    run("candidates")
    _judge(run, tmp_path, {name: "low。代替あり"})
    final = git_repository.git_output(origin, "rev-parse", "main")
    assert final == git_repository.git_output(notes, "rev-parse", "HEAD")
    assert final != ref
    rel_path = entry_path(notes, name).relative_to(notes).as_posix()
    assert "priority: low" in git_repository.git_output(origin, "show", f"main:{rel_path}")
    assert git_repository.git_output(origin, "diff", "--name-only", ref, final) == rel_path


@pytest.mark.parametrize("later", ["none", "append", "clear", "clear-and-remark"])
def test_selection_restores_same_judgment_after_mark_commit_and_local_write_interruption(
    tmp_path: pathlib.Path, notes: pathlib.Path, run: Run, monkeypatch: pytest.MonkeyPatch, later: str
) -> None:
    origin = git_repository.init_bare_repository(tmp_path / "notes-remote")
    git_repository.init_repository(notes, initial_branch="main", origin=str(origin))
    name = _name(1)
    _write_awi_file(notes, name)
    _change(notes, name, "type: awi\n", "type: awi\nsource: agent\n")
    ref = git_repository.commit_all(notes, "before judgment")
    git_repository.run_git(notes, "push", "-u", "origin", "main")
    run("candidates")
    _judge(run, tmp_path, {name: "前の判断"})
    real_write = selection._write

    def interrupted(directory: pathlib.Path, record: selection.Record) -> None:
        if record.judged.get(name) and record.judged[name].text.startswith("low"):
            raise OSError("WI保存後に中断")
        real_write(directory, record)

    with monkeypatch.context() as patch:
        patch.setattr(selection, "_write", interrupted)
        with pytest.raises(OSError, match="WI保存後に中断"):
            selection.judge(runner.root(), "first", {name: "low。回避可"}, private_notes=notes)
    assert selection.has_pending_mark(runner.root())
    assert selection.read(runner.root()).judged[name].text == "前の判断"
    applied_head = git_repository.git_output(origin, "rev-parse", "main")
    assert applied_head != ref
    other = tmp_path / "other"
    if later != "none":
        git_repository.run_git(tmp_path, "clone", "--quiet", str(origin), str(other))
        if later == "append":
            path = entry_path(other, name)
            path.write_text(path.read_text(encoding="utf-8") + "\n通常の追記\n", encoding="utf-8")
            git_repository.commit_all(other, "append")
        else:
            _change(other, name, "priority: low\n", "")
            git_repository.commit_all(other, "clear flag")
            if later == "clear-and-remark":
                _change(other, name, "type: awi\n", "type: awi\npriority: low\n")
                git_repository.commit_all(other, "remark explicitly")
        git_repository.run_git(other, "push", "origin", "main")
        git_repository.run_git(notes, "pull", "--ff-only")
    latest = git_repository.git_output(origin, "rev-parse", "main")
    before_restore = entry_path(notes, name).read_bytes()
    restored = run("candidates")
    assert name in restored
    assert ("low。回避可" in restored) is (later in {"none", "append"})
    if later == "append":
        assert "〔変〕" in restored
    assert not selection.has_pending_mark(runner.root())
    assert entry_path(notes, name).read_bytes() == before_restore
    run("candidates")
    assert git_repository.git_output(origin, "rev-parse", "main") == latest
    assert selection.read(runner.root()).judged[name].text == ("low。回避可" if later in {"none", "append"} else "前の判断")


def test_unconfirmed_idle_change_only_blocks_its_own_judgment(tmp_path: pathlib.Path, notes: pathlib.Path, run: Run) -> None:
    git_repository.init_repository(notes)
    minor, other = map(_name, range(1, 3))
    for name in (minor, other):
        _write_awi_file(notes, name)
    head = git_repository.commit_all(notes, "current")
    run("candidates")
    path = entry_path(notes, minor).relative_to(notes).as_posix()
    selection._write_mark(
        runner.root(),
        notes,
        head,
        "0" * 32,
        (selection.selection_low.Mark(path, "1" * 64, "2" * 64),),
        {minor: selection.Judged("low", 0.0, "unknown")},
    )
    _judge(run, tmp_path, {other: "通常の判断"})
    assert selection.read(runner.root()).judged[other].text == "通常の判断"
    assert selection.has_pending_mark(runner.root())
    assert minor not in selection.read(runner.root()).judged
    _judge(run, tmp_path, {minor: "low"}, code=2)
    assert git_repository.git_output(notes, "rev-parse", "HEAD") == head


def test_selection_never_revives_a_deleted_ordinary_judgment_after_mixed_interruption(
    tmp_path: pathlib.Path, notes: pathlib.Path, run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin = git_repository.init_bare_repository(tmp_path / "notes-remote")
    git_repository.init_repository(notes, initial_branch="main", origin=str(origin))
    minor, other = map(_name, range(1, 3))
    for name in (minor, other):
        _write_awi_file(notes, name)
    _change(notes, minor, "type: awi\n", "type: awi\nsource: agent\n")
    git_repository.commit_all(notes, "before judgment")
    git_repository.run_git(notes, "push", "-u", "origin", "main")
    run("candidates")
    _judge(run, tmp_path, {other: "既にあった判断"})
    real_write = selection._write

    def interrupted(directory: pathlib.Path, record: selection.Record) -> None:
        if record.judged.get(minor) and record.judged[minor].text.startswith("low"):
            raise OSError("WI保存後に中断")
        real_write(directory, record)

    with monkeypatch.context() as patch:
        patch.setattr(selection, "_write", interrupted)
        with pytest.raises(OSError, match="WI保存後に中断"):
            selection.judge(runner.root(), "first", {minor: "low。代替可", other: "中断した普通の判断"}, private_notes=notes)
    assert selection.has_pending_mark(runner.root())
    assert selection.read(runner.root()).judged[other].text == "既にあった判断"
    assert "priority: low" in entry_path(notes, minor).read_text(encoding="utf-8")

    with monkeypatch.context() as patch:

        def locked(*args: object, **kwargs: object) -> None:
            raise selection.Timeout(str(notes / "fixture.lock"))

        patch.setattr(selection.sync, "repo_lock", locked)
        _judge(run, tmp_path, {other: ""})
    assert other not in selection.read(runner.root()).judged
    assert selection.has_pending_mark(runner.root())

    run("candidates")
    recovered = selection.read(runner.root()).judged
    assert recovered[minor].text == "low。代替可"
    assert other not in recovered
    assert not selection.has_pending_mark(runner.root())


def _next(table: str) -> list[str]:
    return shlex.split(next(line for line in table.splitlines() if line.startswith("atk lane create ")))[1:]


def _wis(argv: list[str]) -> list[str]:
    return [value for option, value in itertools.pairwise(argv) if option == "--wi"]


def test_the_shown_command_assigns_the_oldest_repository_and_then_the_next(
    tmp_path: pathlib.Path, notes: pathlib.Path, run: Run, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(assignments, "lane_wis", _REAL_LANE_WIS)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sup")
    monkeypatch.setenv("CLAUDECODE", "1")
    first = tmp_path / "repo"
    second = git_repository.init_repository(
        tmp_path / "bar",
        origin="https://github.com/example/bar.git",
        files={"README.md": "bar", "scripts/lane-commands.json": "{}"},
    )
    git_repository.commit_all(second, "first")
    (first / "README.md").write_text("foo", encoding="utf-8")
    git_repository.commit_all(first, "first")
    settings = {str(path): {"edit": "allow", "path": str(path), "process_loop": True} for path in (first, second)}
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", json.dumps(settings))
    old, other, new = map(_name, range(1, 4))
    _write_awi_file(notes, old)
    _write_awi_file(notes, other, target_repo="github.com/example/bar")
    _write_awi_file(notes, new)

    argv = _next(run("candidates"))
    assert _wis(argv) == [old, new] and str(first) in argv and "--commands-file" not in argv
    with pytest.raises(SystemExit) as result:
        atk.main(argv, home=tmp_path)
    assert result.value.code == 0, capsys.readouterr().err
    capsys.readouterr()

    argv = _next(run("candidates"))
    assert _wis(argv) == [other] and argv[-2:] == ["--commands-file", str(second / "scripts/lane-commands.json")]

    _write_awi_file(notes, added := _name(4), body="# 続き")
    _change(notes, added, "type: awi\n", f"type: awi\ndepends_on: [{old}]\npriority: high\n")
    table = run("candidates")
    argv = _next(table)
    assert "lane-01へ足す" in _line(table, added) and _wis(argv) == [old, new, added]
    with pytest.raises(SystemExit) as result:
        atk.main(argv, home=tmp_path)
    assert result.value.code == 0, capsys.readouterr().err


@pytest.mark.parametrize(
    ("phase", "editing", "joins"),
    [
        ("prepared", False, False),
        ("merging", False, False),
        ("verified", False, False),
        ("git-integrated", False, False),
        ("finalized", True, False),
        ("finalized", False, True),
    ],
)
def test_the_shown_command_succeeds_while_a_lane_is_integrating_or_being_edited(
    phase: str,
    editing: bool,
    joins: bool,
    tmp_path: pathlib.Path,
    notes: pathlib.Path,
    run: Run,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(assignments, "lane_wis", _REAL_LANE_WIS)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sup")
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setattr(listing_candidates.RepositorySnapshot, "lane_limit", 2)
    repo = tmp_path / "repo"
    (repo / "README.md").write_text("foo", encoding="utf-8")
    git_repository.commit_all(repo, "first")

    def assign() -> list[str]:
        argv = _next(run("candidates"))
        with pytest.raises(SystemExit) as result:
            atk.main(argv, home=tmp_path)
        assert result.value.code == 0, capsys.readouterr().err
        capsys.readouterr()
        return _wis(argv)

    done, left, added = map(_name, range(1, 4))
    _write_awi_file(notes, done)
    _write_awi_file(notes, left)
    assert assign() == [done, left]
    path = pathlib.Path(lane_records.list_resources()["records"][0]["record_path"])
    record = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(
        json.dumps({**record, "integration": {"phase": phase}, "processed_wis": [done] if phase == "finalized" else []}),
        encoding="utf-8",
    )
    if editing:
        (pathlib.Path(record["worktree"]) / "README.md").write_text("editing", encoding="utf-8")
    (repo / "README.md").write_text("other lane", encoding="utf-8")
    git_repository.commit_all(repo, "other lane")

    _write_awi_file(notes, added)
    assert assign() == ([done, left, added] if joins else [added])


@pytest.mark.parametrize("limit", [1, 2])
@pytest.mark.parametrize("phase", [None, "verified"])
def test_a_lane_under_submission_is_offered_only_after_it_ends(
    phase: str | None,
    limit: int,
    tmp_path: pathlib.Path,
    notes: pathlib.Path,
    run: Run,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(assignments, "lane_wis", _REAL_LANE_WIS)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sup")
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setattr(listing_candidates.RepositorySnapshot, "lane_limit", limit)
    repo = tmp_path / "repo"
    (repo / "README.md").write_text("foo", encoding="utf-8")
    git_repository.commit_all(repo, "first")

    def create(argv: list[str]) -> None:
        with pytest.raises(SystemExit) as result:
            atk.main(argv, home=tmp_path)
        assert result.value.code == 0, capsys.readouterr().err
        capsys.readouterr()

    running, following, other = map(_name, range(1, 4))
    _write_awi_file(notes, running)
    create(_next(run("candidates")))
    _write_awi_file(notes, following)
    _change(notes, following, "type: awi\n", f"type: awi\ndepends_on: [{running}]\n")
    _write_awi_file(notes, other)
    path = pathlib.Path(lane_records.list_resources()["records"][0]["record_path"])
    saved = path.read_text(encoding="utf-8")
    if phase is not None:
        path.write_text(json.dumps({**json.loads(saved), "integration": {"phase": phase}}), encoding="utf-8")

    with lane_records.lane_locked(path, operation=lane_records.SUBMITTING):
        started = assignments.submitting_since(path)
        table = run("candidates", "--all")
        assert f"lane-01は取り込みの検証中（{started}に開始）" in table and f"終わった後に足すWI: {following}" in table
        assert "ほかに追加を受けられるレーン" not in table
        if limit == 1:
            assert "## 次の割り当て: なし（今始められるものがない" in table and "atk lane create " not in table
        else:
            assert _wis(_next(table)) == [other]
            create(_next(table))
        holder = json.loads(path.with_suffix(".lock").read_text(encoding="utf-8"))
    path.write_text(saved, encoding="utf-8")

    for left in ({"pid": 2**22 + 1}, {"started": "2020-01-01T00:00:00+09:00"}):
        path.with_suffix(".lock").write_text(" " + json.dumps(holder | left), encoding="utf-8")
        table = run("candidates")
        assert "検証中" not in table, "強制終了した取り込みの記録が残っても、足せるレーンとして示す"
    assert _wis(argv := _next(table)) == [running, following]
    create(argv)


@pytest.mark.parametrize(
    ("limit", "accepting", "place"),
    [(2, True, "lane-01へ足す"), (2, False, "新しいレーン"), (1, True, "lane-01へ足す"), (1, False, None)],
)
def test_status_reports_the_same_next_assignment_as_the_table(
    limit: int,
    accepting: bool,
    place: str | None,
    tmp_path: pathlib.Path,
    notes: pathlib.Path,
    run: Run,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(assignments, "lane_wis", _REAL_LANE_WIS)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sup")
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setattr(listing_candidates.RepositorySnapshot, "lane_limit", limit)
    repo = tmp_path / "repo"
    (repo / "README.md").write_text("foo", encoding="utf-8")
    git_repository.commit_all(repo, "first")
    git_repository.init_repository(notes, initial_branch="main")

    def atk_output(*argv: str) -> str:
        with pytest.raises(SystemExit) as result:
            atk.main(list(argv), home=tmp_path)
        captured = capsys.readouterr()
        assert result.value.code == 0, captured.err
        return captured.out

    running, added = _name(1), _name(2)
    _write_awi_file(notes, running)
    git_repository.commit_all(notes, "running")
    atk_output(*_next(run("candidates")))
    if not accepting:
        path = pathlib.Path(lane_records.list_resources()["records"][0]["record_path"])
        record = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({**record, "integration": {"phase": "prepared"}}), encoding="utf-8")
    _write_awi_file(notes, added)
    git_repository.commit_all(notes, "added")

    found = [row for row in json.loads(atk_output("status", "--json"))["attention"] if row["kind"] == "next_assignment"]

    table = run("candidates")
    if place is None:
        assert not found and "## 次の割り当て: なし（どの対象も、レーンが上限で" in table
    else:
        assert found == [{"kind": "next_assignment", "target": "github.com/example/foo", "wis": [added], "place": place}]
        assert f"## 次の割り当て: github.com/example/fooの1件、{place}\n" in table


@pytest.mark.parametrize(
    ("running", "blocked", "shown", "reported"),
    [
        (surplus.TARGET - 1, None, True, True),
        (surplus.TARGET, None, True, False),
        (0, "assignment", False, False),
        (0, "draining", False, False),
        (0, "low", True, True),
        (0, "low_and_full", True, True),
        (0, "normal_and_full", False, False),
    ],
)
def test_surplus_quota_asks_for_improvement_work_only_when_nothing_else_is_assignable(
    running: int,
    blocked: str | None,
    shown: bool,
    reported: bool,
    tmp_path: pathlib.Path,
    notes: pathlib.Path,
    run: Run,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setattr(surplus, "find", lambda _supervisor: [surplus.Surplus("claude", 86, time.time() + 86400, running)])
    if blocked in {"assignment", "normal_and_full"}:
        _write_awi_file(notes, _name(1))
    if blocked in {"low", "low_and_full"}:
        _write_awi_file(notes, _name(1), source="agent\npriority: low")
    if blocked in {"low_and_full", "normal_and_full"}:
        monkeypatch.setattr(selection.selection_lanes, "full", lambda _snapshot: True)
    git_repository.init_repository(notes, initial_branch="main")
    git_repository.commit_all(notes, "queue")
    if blocked == "draining":
        monkeypatch.setattr(drain, "read", lambda _directory: drain.Drain(time.time()))

    table = run("candidates")
    assert ("約86%の見込み" in table) == shown

    with pytest.raises(SystemExit):
        atk.main(["status", "--json"], home=tmp_path)
    found = [row for row in json.loads(capsys.readouterr().out)["attention"] if row["kind"] == "surplus_idle"]
    assert [row["engine"] for row in found] == (["claude"] if reported else [])


def test_a_wi_entrusted_to_another_place_returns_at_the_next_check_and_stays(
    tmp_path: pathlib.Path, notes: pathlib.Path, run: Run
) -> None:
    head, following, urgent, waiting = map(_name, range(1, 5))
    for name in (head, following, urgent, waiting):
        _write_awi_file(notes, name)
    _change(notes, urgent, "type: awi\n", "type: awi\npriority: high\n")
    _change(notes, waiting, "type: awi\n", f"type: awi\ndepends_on: [{head}]\n")
    run("candidates")
    entrust = f"{selection.ENTRUST}: ak@far"
    refused = _judge(run, tmp_path, {urgent: entrust}, code=2)
    assert "priority: high" in refused
    assert "この場所で扱う" in refused.splitlines()[-1] and "candidatesを出し直し" not in refused
    both = _judge(run, tmp_path, {urgent: entrust, _name(9): "順番待ち"}, code=2).splitlines()[-1]
    assert "この場所で扱う" in both and "candidatesを出し直し" in both

    _judge(run, tmp_path, {head: entrust})
    table = run("candidates")
    assert _wis(_next(table)) == [urgent, following], "任せたWIと、それを待つWIは割り当てから外す"
    assert "別の場所に任せたもの（次のキューの再判定まで） 1件" in table
    _judge(run, tmp_path, {head: entrust})
    assert "先行の終了を待つ" in _judge(run, tmp_path, {waiting: entrust}, code=2)

    (runner.root() / periodic.FILE).write_text(json.dumps({"queue": {"at": time.time() + 1}}), encoding="utf-8")
    table = run("candidates")
    assert _wis(_next(table)) == [urgent, head, waiting, following]
    assert "前に1回任せた" in _judge(run, tmp_path, {head: f"{entrust}（2回目）"}, code=2)


def test_an_entrusted_wi_returns_when_the_judgment_is_withdrawn(tmp_path: pathlib.Path, notes: pathlib.Path, run: Run) -> None:
    _write_awi_file(notes, _name(1))
    run("candidates")
    _judge(run, tmp_path, {_name(1): f"{selection.ENTRUST}: ak@far"})
    _judge(run, tmp_path, {_name(1): ""})
    assert _wis(_next(run("candidates"))) == [_name(1)]
    assert "前に1回任せた" in _judge(run, tmp_path, {_name(1): f"{selection.ENTRUST}: ak@far"}, code=2)


def test_surplus_improvements_stay_out_of_the_ordinary_assignment(
    notes: pathlib.Path, run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    ordinary, surplus = _name(1), _name(2)
    for name in (ordinary, surplus):
        _write_awi_file(notes, name, body=f"# 表題{name}\n\n本文")
    before = run("candidates", "--all")
    assert surplus in before[: before.index("## 割り当ての列")], "印がなければ通常の列に入る前提"
    _change(notes, surplus, "type: awi\n", "type: awi\nsource: surplus-improvement\npriority: low\n")
    table = run("candidates", "--all", session="second")
    following, queue, separate = (
        table[table.index(start) : table.index(end) if end else None]
        for start, end in (("## 次の割り当て", "## 割り当ての列"), ("## 割り当ての列", "## 余った"), ("## 余った", None))
    )
    assert ordinary in following and ordinary in queue
    assert surplus not in following + queue and surplus in separate


@pytest.mark.parametrize("waiting", [False, True])
@pytest.mark.parametrize(
    "metadata", ["source: surplus-improvement\npriority: low\n", "source: agent\npriority: low\n", "source: agent\n"]
)
@pytest.mark.parametrize("limited", [True, False])
def test_ordinary_wis_never_join_a_lane_for_surplus_quota(
    limited: bool,
    metadata: str,
    waiting: bool,
    tmp_path: pathlib.Path,
    notes: pathlib.Path,
    run: Run,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(assignments, "lane_wis", _REAL_LANE_WIS)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sup")
    monkeypatch.setenv("CLAUDECODE", "1")
    repo = tmp_path / "repo"
    (repo / "README.md").write_text("foo", encoding="utf-8")
    git_repository.commit_all(repo, "first")
    monkeypatch.setattr(listing_candidates.RepositorySnapshot, "lane_limit", 1)
    improvement, ordinary = _name(1), _name(2)
    _write_awi_file(notes, improvement)
    _change(notes, improvement, "type: awi\n", f"type: awi\n{metadata}")
    branch = git_repository.run_git(repo, "branch", "--show-current").stdout.strip()
    create = ["lane", "create", "--repo", str(repo), "--base-branch", branch]
    option = ["--subscription-only", "claude"] if limited else []
    with pytest.raises(SystemExit) as result:
        atk.main([*create, "--lane", "lane-01", "--wi", improvement, *option], home=tmp_path)
    assert result.value.code == 0, capsys.readouterr().err
    capsys.readouterr()
    if waiting:
        _change(notes, improvement, "type: awi\n", 'type: awi\ncooldown_until: "2099-01-01T00:00:00+09:00"\n')
    _write_awi_file(notes, ordinary)

    table = run("candidates")

    assert _wis(_next(table)) == ([ordinary] if limited else [improvement, ordinary])
    assert ("新しいレーン" in table) == limited
    assert "ほかに追加を受けられるレーン" not in table
    with pytest.raises(SystemExit) as result:
        atk.main(_next(table), home=tmp_path)
    assert result.value.code == 0, capsys.readouterr().err
    shown = {row["record"]["display_lane"] for row in lane_records.list_resources()["records"]}
    assert shown == ({"lane-01", "lane-51"} if limited else {"lane-01"})
