"""別環境へWIを移すbatのコマンドの組を、そのままの形でCLIの入口から確かめる。

batの組（2026-12-07のユーザーの要望）は`atk wi list --pull`、`show --all --skip-pull`、`rm --all --skip-pull`に、
等号付きの`--target-repo`を3つ付けて実行する。
pyfltr: allow-comment
"""

import io
import pathlib
import sys

import pytest

from agent_toolkit import atk
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.wi_entry_files import entry_path
from agent_toolkit._testing.wi_mutations_support import _init_notes_with_origin
from agent_toolkit.atk_test import _setup_notes, _write_awi_file, _write_uwi_file

_REPOSITORIES = ("github.com/ak110/dotfiles", "github.com/ak110/pyfltr", "github.com/ak110/pytilpack")
_FILTER = [f"--target-repo={repository}" for repository in _REPOSITORIES]
_MOVED = ("dotfiles-awi.md", "pyfltr-awi.md", "pytilpack-uwi.md")
_LATE = "pyfltr-late-awi.md"
_KEPT = "other-awi.md"


class _TtyInput(io.StringIO):
    def isatty(self) -> bool:
        return True


@pytest.fixture(name="notes")
def _notes(tmp_path: pathlib.Path) -> pathlib.Path:
    """別の環境が最後のWIを足して送った後の、まだ取り込んでいないprivate-notesを返す。  pyfltr: allow-comment"""
    notes = _setup_notes(tmp_path)
    _write_awi_file(notes, _MOVED[0], target_repo=_REPOSITORIES[0], body="dotfilesの本文")
    _write_awi_file(notes, _MOVED[1], target_repo=_REPOSITORIES[1], body="pyfltrの本文")
    _write_uwi_file(notes, _MOVED[2], question="pytilpackの質問", target_repo=_REPOSITORIES[2])
    _write_awi_file(notes, _KEPT, target_repo="github.com/ak110/other", body="残る本文")
    remote = tmp_path / "origin.git"
    _init_notes_with_origin(notes, remote)
    base = git_repository.git_output(notes, "rev-parse", "HEAD")
    _write_awi_file(notes, _LATE, target_repo=_REPOSITORIES[1], body="後から届いた本文")
    git_repository.commit_all(notes, "added elsewhere")
    git_repository.run_git(notes, "push", "--quiet")
    git_repository.run_git(notes, "reset", "--hard", "--quiet", base)
    return notes


def _run(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], argv: list[str]) -> str:
    with pytest.raises(SystemExit) as finished:
        atk.main(argv, home=tmp_path)
    output = capsys.readouterr()
    assert finished.value.code == 0, output.err
    return output.out


def test_transfer_commands_select_only_the_listed_repositories(
    notes: pathlib.Path, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    listed = _run(tmp_path, capsys, ["wi", "list", "--pull", *_FILTER])
    shown = _run(tmp_path, capsys, ["wi", "show", "--all", "--skip-pull", *_FILTER])
    for name in (*_MOVED, _LATE):
        assert name in listed
        assert name in shown
    assert _KEPT not in listed
    assert _KEPT not in shown
    assert "残る本文" not in shown

    monkeypatch.setattr(sys, "stdin", _TtyInput("y\n"))
    _run(tmp_path, capsys, ["wi", "rm", "--all", "--skip-pull", *_FILTER])

    assert [entry_path(notes, name).exists() for name in (*_MOVED, _LATE)] == [False] * 4
    assert entry_path(notes, _KEPT).exists()
    # 作業ツリーだけで消えていると、次の同期で戻る。送り先へ渡るcommitに削除が入ることまで確かめる。  pyfltr: allow-comment
    assert git_repository.git_output(notes, "status", "--porcelain") == ""
    saved = {path.rsplit("/", 1)[-1] for path in git_repository.git_output(notes, "ls-files").splitlines()}
    assert _KEPT in saved and not saved.intersection((*_MOVED, _LATE))
