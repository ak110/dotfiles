"""別環境へWIを移すためにユーザーがbatファイルで使うコマンドの組を、そのままの形でCLIの入口から確かめる。

batの組（2026-12-07のユーザーの要望）:
    atk wi list --pull <FILTER>
    atk wi show --all --skip-pull <FILTER>
    atk wi rm --all --skip-pull <FILTER>
    FILTER: --target-repo=github.com/ak110/dotfiles --target-repo=github.com/ak110/pyfltr --target-repo=github.com/ak110/pytilpack
"""

import io
import pathlib
import subprocess
import sys

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._testing.atk_support import _make_subprocess_fake
from agent_toolkit._testing.wi_entry_files import entry_path
from agent_toolkit.atk_test import _setup_notes, _write_awi_file, _write_uwi_file

_REPOSITORIES = ("github.com/ak110/dotfiles", "github.com/ak110/pyfltr", "github.com/ak110/pytilpack")
_FILTER = [f"--target-repo={repository}" for repository in _REPOSITORIES]
_MOVED = ("dotfiles-awi.md", "pyfltr-awi.md", "pytilpack-uwi.md")
_KEPT = "other-awi.md"
_PULLS: list[pathlib.Path] = []


class _TtyInput(io.StringIO):
    def isatty(self) -> bool:
        return True


@pytest.fixture(name="notes")
def _notes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    notes = _setup_notes(tmp_path)
    _write_awi_file(notes, _MOVED[0], target_repo=_REPOSITORIES[0], body="dotfilesの本文")
    _write_awi_file(notes, _MOVED[1], target_repo=_REPOSITORIES[1], body="pyfltrの本文")
    _write_uwi_file(notes, _MOVED[2], question="pytilpackの質問", target_repo=_REPOSITORIES[2])
    _write_awi_file(notes, _KEPT, target_repo="github.com/ak110/other", body="残る本文")
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    monkeypatch.setattr(_wi_sync, "pull_remote", lambda notes, **_kwargs: _PULLS.append(notes))
    monkeypatch.setattr(_wi_sync, "commit_and_push", lambda _notes, _message, _paths: None)
    _PULLS.clear()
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
    assert _PULLS
    shown = _run(tmp_path, capsys, ["wi", "show", "--all", "--skip-pull", *_FILTER])
    for name in _MOVED:
        assert name in listed
        assert name in shown
    assert _KEPT not in listed
    assert _KEPT not in shown
    assert "残る本文" not in shown

    monkeypatch.setattr(sys, "stdin", _TtyInput("y\n"))
    _run(tmp_path, capsys, ["wi", "rm", "--all", "--skip-pull", *_FILTER])

    assert [entry_path(notes, name).exists() for name in _MOVED] == [False, False, False]
    assert entry_path(notes, _KEPT).exists()
