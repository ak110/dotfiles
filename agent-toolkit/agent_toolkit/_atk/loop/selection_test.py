import json
import pathlib
from collections.abc import Callable

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import output_file
from agent_toolkit._atk.loop import cli, judgment, runner, selection
from agent_toolkit._atk.wi.layout import entry_path
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.wi_entry_files import HELD_LEASE
from agent_toolkit.atk_test import _setup_notes, _write_awi_file

type Run = Callable[..., str]


@pytest.fixture(name="notes")
def _notes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    repo = git_repository.init_repository(tmp_path / "repo", origin="https://github.com/example/foo.git")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", json.dumps({str(repo): {"edit": "allow", "process_loop": True}}))
    monkeypatch.setattr(judgment, "lane_wis", dict)
    return _setup_notes(tmp_path)


@pytest.fixture(name="run")
def _run(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Run:
    """今のオーケストレーターの会話から`atk wi process-loop`を実行する。  pyfltr: allow-comment"""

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
    """後任の表に前任の判断が載り、読んだ後の本文の変更だけが「変」になる。  pyfltr: allow-comment"""
    same, metadata_only, before_record, after_record, fresh = map(_name, range(1, 6))
    for name in (same, metadata_only, before_record, after_record):
        _write_awi_file(notes, name, body=f"# 表題{name}\n\n本文")
    assert run("candidates").count("〔新〕") == 1 + 1 + 4  # 凡例、件数、4行  # pyfltr: allow-comment

    _change(notes, before_record, "本文", "読んだ後の追記")
    _judge(run, tmp_path, dict.fromkeys((same, metadata_only, before_record, after_record), "lane-02の統合の後"))
    _change(notes, after_record, "本文", "記録の後の追記")
    _change(notes, metadata_only, "type: awi\n", "type: awi\nsource: intervene\n")
    _write_awi_file(notes, fresh, body="# 新着\n\n本文")

    table = run("candidates", session="second")
    marks = {name: _line(table, name).split("〔")[1][0] for name in (same, metadata_only, before_record, after_record, fresh)}
    assert marks == {same: "済", metadata_only: "済", before_record: "変", after_record: "変", fresh: "新"}
    assert f"表題{same}" in _line(table, same) and _line(table, same).endswith("lane-02の統合の後")

    _judge(run, tmp_path, {same: ""}, session="second")
    assert "〔新〕" in _line(run("candidates", session="second"), same)


def test_rows_tell_how_each_candidate_can_be_assigned(notes: pathlib.Path, run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    assigned, others, waiting, merge, own = map(_name, range(1, 6))
    for name in (assigned, others, waiting, merge, own):
        _write_awi_file(notes, name)
    _change(notes, others, "state: inbox\n", f"state: processing\n{HELD_LEASE}")
    _change(notes, own, "state: inbox\n", "state: processing\n")
    _change(notes, waiting, "type: awi\n", f"type: awi\ndepends_on: [{merge}]\n")
    _change(notes, merge, "type: awi\n", "type: awi\nmerge_branch: feat/done\n")
    monkeypatch.setattr(judgment, "lane_wis", lambda: {"lane-01": frozenset({assigned})})

    table = run("candidates")

    assert "未割当の候補 3件" in table
    assert f"先行WI待ち（{merge}）" in _line(table, waiting)
    assert " マージ用 " in _line(table, merge)
    assert " 再開 " in _line(table, own)
    assert f"割り当て済み1件、他の会話が処理中1件（{others}）" in table


def test_newer_settled_rows_are_grouped_by_judgment(tmp_path: pathlib.Path, notes: pathlib.Path, run: Run) -> None:
    """表題を省いた候補も、判断とファイル名は既定の表に残る。  pyfltr: allow-comment"""
    names = [_name(number) for number in range(1, selection.OLDEST_LIMIT + 5)]
    for name in names:
        _write_awi_file(notes, name)
    _change(notes, names[-1], "type: awi\n", f"type: awi\ndepends_on: [{names[0]}]\n")
    run("candidates")
    _judge(run, tmp_path, {**dict.fromkeys(names, "順番待ち"), names[-2]: "lane-02の統合の後"})

    table = run("candidates", session="second")
    assert _listed(table) == names[: selection.OLDEST_LIMIT]
    assert "残りの〔済〕4件" in table
    assert f"- 順番待ち: {names[-4]}、{names[-3]}\n" in table
    assert f"- lane-02の統合の後: {names[-2]}\n" in table
    assert f"- 先行WI待ち（{names[0]}） 順番待ち: {names[-1]}\n" in table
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
    _change(notes, waiting, "type: awi\n", f"type: awi\ndepends_on: [{names[0]}]\n")

    table = run("candidates")
    assert _listed(table) == [*names[: selection.OLDEST_LIMIT], body, waiting, unjudged]
    assert f"未割当の候補 {len(names)}件" in table
    assert "変わらない候補: 2件" in table and unchanged not in table

    assert _listed(run("candidates")) == [*names[: selection.OLDEST_LIMIT], body, unjudged]


def test_full_table_of_a_hundred_judged_candidates_is_printed(tmp_path: pathlib.Path, notes: pathlib.Path, run: Run) -> None:
    """上限の長さの判断が付いた100件でも、保存先だけの出力に替わらない。  pyfltr: allow-comment"""
    names = [_name(number) for number in range(1, 101)]
    for name in names:
        _write_awi_file(notes, name, body="# " + "題" * 60 + "\n\n本文")
    run("candidates")
    _judge(run, tmp_path, dict.fromkeys(names, "判" * selection.TEXT_LIMIT))
    assert len(run("candidates", "--all").encode()) < output_file.AUTO_SAVE_THRESHOLD_BYTES


@pytest.mark.parametrize(
    ("bad", "reason"),
    [
        ({_name(9): "候補でないWI"}, "候補の表にない"),
        ({_name(3): "割り当て済みのWI"}, "候補の表にない"),
        ({_name(1): "長" * (selection.TEXT_LIMIT + 1)}, "文字以内"),
        ({_name(1): "1行目\n2行目"}, "改行"),
        ([], "JSONオブジェクト"),
    ],
)
def test_invalid_input_records_nothing(
    tmp_path: pathlib.Path, notes: pathlib.Path, run: Run, monkeypatch: pytest.MonkeyPatch, bad: object, reason: str
) -> None:
    for number in (1, 2, 3):
        _write_awi_file(notes, _name(number))
    monkeypatch.setattr(judgment, "lane_wis", lambda: {"lane-01": frozenset({_name(3)})})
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
