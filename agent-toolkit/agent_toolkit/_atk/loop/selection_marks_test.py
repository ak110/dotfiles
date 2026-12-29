import pathlib

import pytest

from agent_toolkit._atk.loop import runner, selection
from agent_toolkit._atk.loop.selection_test import Run, _change, _judge, _line, _listed, _name
from agent_toolkit._atk.loop.selection_test import _notes as _notes
from agent_toolkit._atk.loop.selection_test import _run as _run
from agent_toolkit._atk.wi.layout import entry_path
from agent_toolkit._testing import git_repository
from agent_toolkit.atk_test import _write_awi_file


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
    assert not selection.has_pending_mark(runner.root())


@pytest.mark.parametrize("interrupted", [False, True])
def test_retry_low_after_an_upstream_edit_without_a_receipt(
    tmp_path: pathlib.Path, notes: pathlib.Path, run: Run, monkeypatch: pytest.MonkeyPatch, interrupted: bool
) -> None:
    origin = git_repository.init_bare_repository(tmp_path / "notes-remote")
    git_repository.init_repository(notes, initial_branch="main", origin=str(origin))
    name = _name(1)
    _write_awi_file(notes, name)
    _change(notes, name, "type: awi\n", "type: awi\nsource: agent\n")
    git_repository.commit_all(notes, "before judgment")
    git_repository.run_git(notes, "push", "-u", "origin", "main")
    other = tmp_path / "other"
    git_repository.run_git(tmp_path, "clone", "--quiet", str(origin), str(other))
    _change(other, name, "source: agent", "source: agent\nkind: bug")
    git_repository.commit_all(other, "upstream edit")
    run("candidates")
    save = selection.selection_low.wi_save.write

    def concurrent_edit(path: pathlib.Path, content: str) -> None:
        git_repository.run_git(other, "push", "origin", "main")
        if interrupted:
            raise SystemExit("保存前に中断")
        save(path, content)

    with monkeypatch.context() as patch:
        patch.setattr(selection.selection_low.wi_save, "write", concurrent_edit)
        with pytest.raises(SystemExit if interrupted else RuntimeError, match="保存前に中断" if interrupted else "上流で"):
            selection.judge(runner.root(), "first", {name: "low"}, private_notes=notes)
    assert selection.has_pending_mark(runner.root()) is interrupted
    git_repository.run_git(notes, "pull", "--ff-only")
    run("candidates")
    assert not selection.has_pending_mark(runner.root())
    assert name not in selection.read(runner.root()).judged
    _judge(run, tmp_path, {name: "low。再判断"})
    assert selection.read(runner.root()).judged[name].text == "low。再判断"
    saved = entry_path(notes, name).read_text(encoding="utf-8")
    assert "kind: bug" in saved and "priority: low" in saved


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
    if later == "none":
        git_repository.run_git(notes, "update-ref", "refs/remotes/origin/main", ref)
        _judge(run, tmp_path, {name: "別の判断"}, code=2)
        git_repository.run_git(notes, "reset", "--keep", ref)
        _judge(run, tmp_path, {name: "別の判断"}, code=2)
        git_repository.run_git(notes, "pull", "--ff-only")
    else:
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
