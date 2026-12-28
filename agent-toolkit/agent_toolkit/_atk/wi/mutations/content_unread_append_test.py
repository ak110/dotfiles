import datetime
import pathlib
import re

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import frontmatter, user_comment
from agent_toolkit._atk.wi.mutations import content as mutation_content
from agent_toolkit._git import command as git_command
from agent_toolkit._testing import git_repository as git
from agent_toolkit._testing.wi_bodies import AGENT_AWI_BODY
from agent_toolkit._testing.wi_mutations_content_support import _edit_body_args
from agent_toolkit.atk_test import _setup_notes, _setup_notes_with_pending_commit, _write_awi_file

pytestmark = [
    pytest.mark.usefixtures("leaf_git_commands"),
    pytest.mark.cpu_limit(2.0, reason="追記・保存・期限の変更を実Gitの履歴に作り、その履歴から判定する公開CLIの結合境界。"),
]

_ITEM = "20261007-010614-901.md"
_REPO = "--target-repo=github.com/example/foo"
_DRAFT = f"{AGENT_AWI_BODY}\n\n担当が直した段落。\n\n## 完成条件\n\n### 確認\n\n担当の条件。\n"
_APPENDED = "## 追記: 比べる案\n\n実装の前に案を2つ比べる。\n"
_SAME_LINES_AS_DRAFT = "## 完成条件\n\n### 確認\n\n本文\n対象と反映先\n着手しないでください。\n"


@pytest.fixture(name="item")
def _item(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    monkeypatch.setenv("CLAUDECODE", "1")
    notes = _setup_notes_with_pending_commit(tmp_path, pending=False)
    path = _write_awi_file(notes, _ITEM, body=AGENT_AWI_BODY, source="test")
    git.commit_all(notes, "chore: add 1 awi item")
    git.run_git(notes, "push", "origin", "main")
    return path


def _run(home: pathlib.Path, args: list[str]) -> object:
    with pytest.raises(SystemExit) as result:
        atk.main(args, home=home)
    return result.value.code


def _append(home: pathlib.Path, text: str) -> None:
    assert _run(home, [*_edit_body_args(home, _ITEM, text, append=True), _REPO]) == 0


def _replace(home: pathlib.Path, *options: str, draft: str = _DRAFT) -> object:
    return _run(home, [*_edit_body_args(home, _ITEM, draft), _REPO, *options])


def _clone(home: pathlib.Path) -> pathlib.Path:
    other = home / "other"
    git.run_git(home, "clone", "--quiet", str(home / "origin.git"), str(other))
    return other


def _settle_on_another_host(item: pathlib.Path, other: pathlib.Path) -> None:
    remote = other / item.relative_to(item.parents[2])
    settled = remote.read_text(encoding="utf-8").replace("state: inbox", "state: adopted")
    remote.write_text(settled.rstrip("\n") + "\n\n## 処理結果\n\n- 採用した\n", encoding="utf-8")
    git.commit_all(other, "chore: process 1 entry (adopted)")
    git.run_git(other, "push", "origin", "HEAD:main")


def _offered(err: str) -> list[str]:
    action = err.partition("次の操作: ")[2]
    return [f"--drop-append {value}" for value in re.findall(r"([0-9a-f]{10})「", action)]


@pytest.mark.parametrize("options", [[], ["--detail"]], ids=["plain", "detail"])
def test_replacement_shows_unread_appends_until_each_is_confirmed(
    item: pathlib.Path, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], options: list[str]
) -> None:
    _append(tmp_path, _APPENDED)
    before = item.read_bytes()
    capsys.readouterr()

    assert _replace(tmp_path, *options, "--dry-run") == 1
    assert "実装の前に案を2つ比べる。" in capsys.readouterr().err
    assert _replace(tmp_path, *options) == 1
    first = capsys.readouterr().err
    assert item.read_bytes() == before
    assert "実装の前に案を2つ比べる。" in first

    _append(tmp_path, _SAME_LINES_AS_DRAFT)
    capsys.readouterr()
    confirmed = " ".join(_offered(first)).split()
    options = [*options, *confirmed]
    assert _replace(tmp_path, *options) == 1
    second = capsys.readouterr().err
    assert "着手しないでください。" in second and "案を2つ比べる" not in second
    assert "## 処理結果" not in first + second

    assert _replace(tmp_path, *options, *" ".join(_offered(second)).split()) == 0, capsys.readouterr().err
    saved = item.read_text(encoding="utf-8")
    assert "担当が直した段落。" in saved and "着手しないでください。" not in saved


def test_replacement_that_keeps_the_append_is_saved_at_once(item: pathlib.Path, tmp_path: pathlib.Path) -> None:
    assert _replace(tmp_path, draft=f"{AGENT_AWI_BODY}\n\n初めの詳細化。\n") == 0
    _append(tmp_path, _APPENDED)
    assert _replace(tmp_path, draft=f"{_DRAFT}\n{_APPENDED}") == 0
    assert _replace(tmp_path) == 0
    assert "案を2つ比べる" not in item.read_text(encoding="utf-8")


def _save_without_body_change(item: pathlib.Path, home: pathlib.Path, monkeypatch: pytest.MonkeyPatch, save: str) -> None:
    if save == "cooldown":
        until = ["--cooldown-until", "2099-01-01T00:00:00+09:00", "--cooldown-reason", "外部の期日"]
        assert _run(home, ["wi", "edit", _ITEM, _REPO, *until]) == 0
    else:
        parsed = frontmatter.parse_frontmatter(item.read_text(encoding="utf-8"))
        assert parsed is not None
        with monkeypatch.context() as human:
            human.delenv("CLAUDECODE")
            assert _replace(home, draft=user_comment.update_user_comment(parsed[1], "ユーザーの要求")) == 0
        assert "ユーザーの要求" in item.read_text(encoding="utf-8")


@pytest.mark.parametrize("save", ["cooldown", "user-comment"])
def test_save_that_keeps_the_body_does_not_hide_an_append(
    item: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    save: str,
) -> None:
    _append(tmp_path, _APPENDED)
    _save_without_body_change(item, tmp_path, monkeypatch, save)
    capsys.readouterr()

    assert _replace(tmp_path) == 1
    assert "実装の前に案を2つ比べる。" in capsys.readouterr().err


def test_append_replayed_onto_another_host_is_still_found(
    item: pathlib.Path, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = item.parents[2]
    _append(tmp_path, _APPENDED)
    local = git.git_output(notes, "rev-parse", "HEAD")
    other = _clone(tmp_path)
    (other / "other.txt").write_text("別のホスト\n", encoding="utf-8")
    git.commit_all(other, "other host")
    git.run_git(other, "push", "origin", "HEAD:main")
    assert _run(tmp_path, ["wi", "pull"]) == 0
    replayed = git.git_output(notes, "log", "-1", "--format=%H", "--grep=append wi item")
    assert replayed != local
    capsys.readouterr()

    assert _replace(tmp_path) == 1
    refused = capsys.readouterr().err
    assert "実装の前に案を2つ比べる。" in refused
    assert _replace(tmp_path, *" ".join(_offered(refused)).split()) == 0


@pytest.mark.parametrize("append_first", [True, False], ids=["append-made-first", "replacement-made-first"])
def test_append_that_arrived_under_an_unsent_replacement_is_shown(
    item: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    append_first: bool,
) -> None:
    notes = item.parents[2]
    first = f"{AGENT_AWI_BODY}\n\n初めの詳細化。\n"
    other = _clone(tmp_path)
    assert _replace(tmp_path, draft=first) == 0
    saved = int(git.git_output(notes, "log", "-1", "--format=%at"))
    remote = other / item.relative_to(notes)
    remote.write_text(remote.read_text(encoding="utf-8").rstrip("\n") + f"\n\n## 処理結果\n\n{_APPENDED}", encoding="utf-8")
    made = datetime.datetime.fromtimestamp(saved + (-60 if append_first else 60), datetime.UTC).isoformat()
    git.commit_all(other, "chore: append wi item", env=git_command.repository_environment(GIT_AUTHOR_DATE=made))
    git.run_git(other, "push", "origin", "HEAD:main")
    with monkeypatch.context() as same_second:
        same_second.setenv("GIT_COMMITTER_DATE", f"@{saved} +0000")
        assert _run(tmp_path, ["wi", "pull"]) == 0
    assert git.git_output(notes, "log", "-2", "--format=%s").splitlines() == ["chore: edit wi item", "chore: append wi item"]
    before = item.read_bytes()
    assert "案を2つ比べる" in before.decode()
    capsys.readouterr()

    assert _replace(tmp_path) == 1
    refused = capsys.readouterr().err
    assert "実装の前に案を2つ比べる。" in refused and item.read_bytes() == before
    assert _replace(tmp_path, *" ".join(_offered(refused)).split()) == 0
    assert "案を2つ比べる" not in item.read_text(encoding="utf-8")


def _assert_shown_then_droppable(home: pathlib.Path, item: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    before = item.read_bytes()
    assert "案を2つ比べる" in before.decode()
    capsys.readouterr()
    assert _replace(home) == 1
    refused = capsys.readouterr().err
    assert "実装の前に案を2つ比べる。" in refused and item.read_bytes() == before
    assert _replace(home, *" ".join(_offered(refused)).split()) == 0, capsys.readouterr().err
    assert "案を2つ比べる" not in item.read_text(encoding="utf-8")


@pytest.mark.parametrize("then", ["left-uncommitted", "recovered-by-wi-commit", "cooldown", "user-comment"])
def test_append_whose_commit_was_refused_is_shown(
    item: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    then: str,
) -> None:
    notes = item.parents[2]
    hooks = tmp_path / "refusing-hooks"
    hooks.mkdir()
    hook = hooks / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    git.run_git(notes, "config", "core.hooksPath", hooks.as_posix())
    assert _run(tmp_path, [*_edit_body_args(tmp_path, _ITEM, _APPENDED, append=True), _REPO]) != 0
    git.run_git(notes, "config", "--unset", "core.hooksPath")
    assert git.git_output(notes, "status", "--porcelain") != ""
    if then in ("cooldown", "user-comment"):
        _save_without_body_change(item, tmp_path, monkeypatch, then)
        assert git.git_output(notes, "status", "--porcelain") == ""
    if then == "recovered-by-wi-commit":
        assert _run(tmp_path, ["wi", "commit"]) == 0
        assert git.git_output(notes, "log", "-1", "--format=%s") != "chore: append wi item"
    _assert_shown_then_droppable(tmp_path, item, capsys)


@pytest.mark.parametrize("later", ["chore: add 1 awi item", "chore: edit wi item"], ids=["add", "edit"])
def test_append_carried_by_a_later_commit_after_a_replay_is_shown(
    item: pathlib.Path, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], later: str
) -> None:
    notes = item.parents[2]
    second = _write_awi_file(notes, "20261007-010614-902.md", body=AGENT_AWI_BODY, source="test")
    git.commit_all(notes, "chore: add 1 awi item")
    git.run_git(notes, "push", "origin", "main")
    other = _clone(tmp_path)
    _append(tmp_path, _APPENDED)
    second.write_text(second.read_text(encoding="utf-8") + "\n別の項目。\n", encoding="utf-8")
    git.commit_all(notes, later)
    _settle_on_another_host(item, other)
    assert _run(tmp_path, ["wi", "pull"]) == 0
    assert git.git_output(notes, "log", "-1", "--format=%s", "--", item.relative_to(notes).as_posix()) == later
    _assert_shown_then_droppable(tmp_path, item, capsys)


@pytest.mark.parametrize("save", ["cooldown", "user-comment"])
def test_append_carried_by_a_save_without_body_change_after_a_replay_is_shown(
    item: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    save: str,
) -> None:
    other = _clone(tmp_path)
    _append(tmp_path, _APPENDED)
    _save_without_body_change(item, tmp_path, monkeypatch, save)
    _settle_on_another_host(item, other)
    assert _run(tmp_path, ["wi", "pull"]) == 0
    _assert_shown_then_droppable(tmp_path, item, capsys)


def test_own_replacement_replayed_onto_another_host_does_not_stop_the_next_one(
    item: pathlib.Path, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = item.parents[2]
    other = _clone(tmp_path)
    assert _replace(tmp_path, draft=f"{AGENT_AWI_BODY}\n\n初めの詳細化。\n") == 0
    (other / "other.txt").write_text("別のホスト\n", encoding="utf-8")
    git.commit_all(other, "other host")
    git.run_git(other, "push", "origin", "HEAD:main")
    assert _run(tmp_path, ["wi", "pull"]) == 0
    assert git.git_output(notes, "log", "-1", "--skip=1", "--format=%s") == "other host"
    assert _replace(tmp_path) == 0, capsys.readouterr().err


def test_next_action_alone_names_each_append_and_how_to_read_it(
    item: pathlib.Path, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    del item
    _append(tmp_path, _APPENDED + "長い説明の行。\n" * 4000)
    _append(tmp_path, "見出しのない連絡。\n")
    capsys.readouterr()

    assert _replace(tmp_path) == 1
    err = capsys.readouterr().err
    action = next(line for line in err.splitlines() if line.startswith("次の操作: "))
    assert "2件" in action and f"`atk wi show {_ITEM}`" in action
    assert "「追記: 比べる案」" in action and "「見出しのない連絡。」" in action
    assert re.search(r"--drop-append [0-9a-f]", action) is None
    assert len(action) < 500


@pytest.mark.parametrize("dry_run", [True, False])
def test_partly_kept_append_is_saved_and_lost_lines_are_shown(
    item: pathlib.Path, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], dry_run: bool
) -> None:
    del item
    _append(tmp_path, "## 追記: 要件\n\n- 要件い\n- 要件ろ\n- 要件は\n")
    capsys.readouterr()
    assert _replace(tmp_path, *(["--dry-run"] if dry_run else []), draft=f"{_DRAFT}\n- 要件い\n- 要件ろ\n") == 0
    out = capsys.readouterr().out
    assert "- 要件は" in out and "- 要件ろ" not in out.partition("情報: 追記")[2]


def test_append_of_lines_already_in_the_body_does_not_stop_a_replacement(item: pathlib.Path, tmp_path: pathlib.Path) -> None:
    del item
    assert _replace(tmp_path) == 0
    _append(tmp_path, "担当が直した段落。\n")
    assert _replace(tmp_path) == 0


@pytest.mark.parametrize("history", ["no-repository", "no-commit"])
def test_replacement_without_history_is_not_refused(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], history: str
) -> None:
    monkeypatch.setenv("CLAUDECODE", "1")
    notes = _setup_notes(tmp_path)
    _write_awi_file(notes, _ITEM, body=AGENT_AWI_BODY, source="test")
    if history == "no-commit":
        git.init_repository(notes, initial_branch="main")
    assert _replace(tmp_path, "--dry-run") == 0, capsys.readouterr().err


@pytest.mark.parametrize("ref", ["", "壊れた文字列\n", "0123456789" * 4 + "\n"], ids=["empty", "garbage", "missing-commit"])
@pytest.mark.parametrize("options", [[], ["--dry-run"]], ids=["save", "dry-run"])
def test_unreadable_history_stops_a_replacement_before_writing(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, ref: str, options: list[str]
) -> None:
    monkeypatch.setenv("CLAUDECODE", "1")
    notes = _setup_notes(tmp_path)
    git.run_git(notes, "init", "--quiet", "--ref-format=files", "--initial-branch=main")
    path = _write_awi_file(notes, _ITEM, body=AGENT_AWI_BODY, source="test")
    git.commit_all(notes, "chore: add 1 awi item")
    path.write_text(path.read_text(encoding="utf-8") + f"\n{_APPENDED}", encoding="utf-8")
    before = path.read_bytes()
    (notes / ".git" / "refs" / "heads" / "main").write_text(ref, encoding="utf-8")
    assert _replace(tmp_path, *options) != 0
    assert path.read_bytes() == before


def test_unknown_id_is_reported_and_not_offered_again(
    item: pathlib.Path, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    before = item.read_bytes()
    unknown = ["--drop-append", "0123456789"]
    assert _replace(tmp_path, *unknown) == 1
    assert "0123456789" in capsys.readouterr().err and item.read_bytes() == before
    _append(tmp_path, _APPENDED)
    capsys.readouterr()
    assert _replace(tmp_path, *unknown) == 1
    err = capsys.readouterr().err
    assert "`--drop-append 0123456789`を外す" in err and len(_offered(err)) == 1


def test_conflict_while_saving_leads_to_reading_the_change(
    item: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    original = mutation_content.edit_entry_content

    def interrupted(*args: object, **options: object) -> bool:
        monkeypatch.setattr(mutation_content, "edit_entry_content", original)
        _append(tmp_path, _APPENDED)
        return original(*args, **options)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

    monkeypatch.setattr(mutation_content, "edit_entry_content", interrupted)
    assert _replace(tmp_path) == 1
    assert f"`atk wi show {_ITEM}`" in capsys.readouterr().err
    assert _replace(tmp_path) == 1
    assert "実装の前に案を2つ比べる。" in capsys.readouterr().err
    assert "案を2つ比べる" in item.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "options",
    [["--append", "--drop-append", "0123456789"], ["--drop-append", "追記"]],
    ids=["with-append", "not-an-id"],
)
def test_drop_append_rejects_misuse(item: pathlib.Path, tmp_path: pathlib.Path, options: list[str]) -> None:
    before = item.read_bytes()
    assert _replace(tmp_path, *options) == 2
    assert item.read_bytes() == before
